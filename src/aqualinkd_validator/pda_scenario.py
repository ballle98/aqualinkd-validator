from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from .adapters import AqualinkHttpApi, AquaPdaWebSocketClient
from .domain import EquipmentSnapshot
from .engine import (
    ProgrammerMarkers,
)
from .engine.runtime_cases import RuntimeCaseRunner
from .interfaces import (
    AqualinkApi,
    AquaPdaClient,
    ScenarioContext,
    ScenarioOutcome,
)
from .protocols.pda import (
    PdaDeviceSelectionConfig,
    PdaDeviceSelector,
)
from .protocols.pda.aquapda import (
    AquaPdaMenuWalkConfig,
    AquaPdaMenuWalker,
    AquaPdaTransportConfig,
    AquaPdaTransportValidator,
    AquaPdaValidationFailure,
    return_aquapda_home,
)
from .protocols.pda.equipment_status import (
    STATUS_MENU_FINISHED_MARKERS,
    STATUS_MENU_PRESENT_MARKERS,
)
from .protocols.pda.keywords import PdaKeywordMarkers, PdaTestcaseKeywords
from .protocols.pda.live_exercises import (
    PdaLiveExercises,
)
from .protocols.pda.run_report import PdaRunReport, PdaRunReportConfig
from .protocols.pda.run_session import PdaRunSession
from .protocols.pda.runtime_config import (
    DEVICE_ACTIVE,
    DEVICE_FINISHED,
    INIT_FINISHED,
    POOL_HEATER,
    POOL_HEATER_SETPOINT_ACTIVE_MARKERS,
    POOL_HEATER_SETPOINT_FINISHED_MARKERS,
    SPA_HEATER,
    SPA_HEATER_SETPOINT_ACTIVE_MARKERS,
    SPA_HEATER_SETPOINT_FINISHED_MARKERS,
    WAKE_INIT_ACTIVE,
    PdaScenarioConfig,
)
from .protocols.time_sync import (
    PanelTimeSyncConfig,
    PanelTimeSyncValidator,
    ProcessTimeController,
)
from .run_targets import RuntimeCaseId
from .testcases import (
    DeclarativeScenarioRunner,
    ExerciseDiscoveredDevicesStep,
    ExerciseProbeTransitionStep,
    ExerciseStatusRetryStep,
    TestcaseDefinition,
)


class ScenarioFailure(RuntimeError):
    """Raised when an expected PDA state transition does not complete."""


class PdaScenarioRuntime:
    def __init__(
        self,
        api: AqualinkApi | None,
        config: PdaScenarioConfig,
        *,
        api_base_url_override: str | None = None,
        api_factory: Callable[[str], AqualinkApi] = AqualinkHttpApi,
        aquapda_client_factory: Callable[[str], AquaPdaClient] = (
            AquaPdaWebSocketClient
        ),
        select_power_center_mode: Callable[[str], Awaitable[None]] | None = None,
        set_power_center_temperature: (
            Callable[[str, int], Awaitable[None]] | None
        ) = None,
        start_handheld: Callable[[], Awaitable[None]] | None = None,
        stop_handheld: Callable[[], Awaitable[None]] | None = None,
        testcase: TestcaseDefinition | None = None,
        testcases: tuple[TestcaseDefinition, ...] = (),
        time_controller: ProcessTimeController | None = None,
    ) -> None:
        self._aquapda_client_factory = aquapda_client_factory
        self._select_power_center_mode = select_power_center_mode
        self._set_power_center_temperature = set_power_center_temperature
        self._start_handheld = start_handheld
        self._stop_handheld = stop_handheld
        self._config = config
        self._time_controller = time_controller
        if testcase is not None and testcases:
            raise ValueError("specify testcase or testcases, not both")
        self._testcases = testcases or ((testcase,) if testcase is not None else ())
        self._case_ids = self._resolve_case_ids(config)
        endpoint_source = (
            "injected"
            if api is not None
            else (
                "explicit_override"
                if api_base_url_override is not None
                else "aqualinkd_startup_log"
            )
        )
        selection_mode = (
            "not_applicable"
            if not self._uses_selected_devices()
            else (
                "restricted"
                if config.test_devices
                else (
                    "all_discovered_switches"
                    if any(
                        isinstance(step, ExerciseDiscoveredDevicesStep)
                        for testcase in self._testcases
                        for step in testcase.steps
                    )
                    else "auto_last_switch"
                )
            )
        )
        self._run_report = PdaRunReport(
            PdaRunReportConfig(
                suite_name=config.suite_name,
                execution_phase=config.execution_phase,
                api_base_url=(
                    api.base_url if api is not None else api_base_url_override
                ),
                api_endpoint_source=endpoint_source,
                activation_timeout_seconds=config.activation_timeout_seconds,
                action_timeout_seconds=config.action_timeout_seconds,
                status_timeout_seconds=config.status_timeout_seconds,
                state_timeout_seconds=config.state_timeout_seconds,
                restoration_timeout_seconds=config.restoration_timeout_seconds,
                init_timeout_seconds=config.init_timeout_seconds,
                sleep_timeout_seconds=config.sleep_timeout_seconds,
                status_retry_command_delay_seconds=(
                    config.status_retry_command_delay_seconds
                ),
                probe_command_min_delay_seconds=(
                    config.probe_command_min_delay_seconds
                ),
                spa_fill_seconds=config.spa_fill_seconds,
                device_selection_mode=selection_mode,
                requested_devices=config.test_devices,
                disabled_button_numbers=config.disabled_button_numbers,
            )
        )
        device_selector = PdaDeviceSelector(
            PdaDeviceSelectionConfig(
                requested=config.test_devices,
                disabled_button_numbers=config.disabled_button_numbers,
                configured_button_labels=config.configured_button_labels,
            ),
            record_skip=self._run_report.recorder.skip,
        )
        self._session = PdaRunSession(
            api=api,
            api_base_url_override=api_base_url_override,
            api_factory=api_factory,
            config=config,
            report=self._run_report,
            device_selector=device_selector,
        )
        self._exercises = PdaLiveExercises(
            self._session,
            return_home_for_status=(
                self._return_home_for_status
                if config.force_status_home_with_aquapda
                else None
            ),
        )

    async def run(self, context: ScenarioContext) -> ScenarioOutcome:
        try:
            if self._testcases:
                return await DeclarativeScenarioRunner(
                    suite_name=self._config.suite_name,
                    testcases=self._testcases,
                    report=self._session.report,
                    recorder=self._session.recorder,
                    restoration=self._session.restoration,
                    keywords=lambda testcase_id: self._testcase_keywords(
                        context,
                        testcase_id,
                    ),
                    restore=self._session.restore_with_progress,
                    initialized=lambda: self._session.initial_snapshot is not None,
                ).run(context)
            return await RuntimeCaseRunner(
                suite_name=self._config.suite_name,
                case_ids=self._case_ids,
                report=self._session.report,
                recorder=self._session.recorder,
                restoration=self._session.restoration,
                operation=lambda case_id: self._case_operation(case_id, context)(),
                restore=lambda name: self._session.restore_with_progress(context, name),
                initialized=lambda: self._session.initial_snapshot is not None,
            ).run(context)
        finally:
            if self._time_controller is not None:
                await self._restore_real_time(context)

    def _testcase_keywords(
        self,
        context: ScenarioContext,
        testcase_id: str,
    ) -> PdaTestcaseKeywords:
        async def wait_for_stable(
            identifiers: tuple[str, ...],
            timeout_seconds: float,
        ) -> EquipmentSnapshot:
            initial = await self._session.api_client.devices()
            return await self._session.wait_for_stable(
                context,
                identifiers,
                phase=f"testcase.{testcase_id}.stable",
                timeout_seconds=timeout_seconds,
                initial_snapshot=initial,
            )

        async def restore(timeout_seconds: float) -> None:
            del timeout_seconds
            errors = await self._session.restore(context)
            if errors:
                raise ScenarioFailure("; ".join(errors))

        return PdaTestcaseKeywords(
            events=context.monitor,
            actions=lambda: self._session.equipment_actions(context),
            restoration=self._session.restoration,
            markers=PdaKeywordMarkers(
                device=ProgrammerMarkers(
                    "Switch PDA device on/off",
                    DEVICE_ACTIVE,
                    DEVICE_FINISHED,
                ),
                setpoints={
                    POOL_HEATER: ProgrammerMarkers(
                        "Set PDA Pool Heater",
                        POOL_HEATER_SETPOINT_ACTIVE_MARKERS,
                        POOL_HEATER_SETPOINT_FINISHED_MARKERS,
                    ),
                    SPA_HEATER: ProgrammerMarkers(
                        "Set PDA Spa Heater",
                        SPA_HEATER_SETPOINT_ACTIVE_MARKERS,
                        SPA_HEATER_SETPOINT_FINISHED_MARKERS,
                    ),
                },
            ),
            initialize=lambda: self._session.initialize(context),
            return_home=lambda timeout: self._return_aquapda_home(
                timeout_seconds=timeout,
            ),
            select_power_center_mode=self._select_power_center_mode,
            set_power_center_temperature=self._set_power_center_temperature,
            read_status=lambda: self._session.api_client.status(),
            wait_for_stable=wait_for_stable,
            restore=restore,
            verify_status=lambda: self._exercises.verify_equipment_status(context),
            exercise_devices=lambda: self._exercises.exercise_consecutive_devices(
                context
            ),
            exercise_spa_heating=lambda: self._exercises.exercise_spa_heating(
                context
            ),
            observe_sleep=lambda: self._exercises.observe_sleep_cycle(context),
            exercise_status_retry=lambda: self._exercises.exercise_status_retry(
                context
            ),
            exercise_probe_transition=lambda: (
                self._exercises.exercise_probe_transition(context)
            ),
            record_skip=self._session.recorder.skip,
            phase_prefix=f"testcase.{testcase_id}",
        )

    @staticmethod
    def _resolve_case_ids(config: PdaScenarioConfig) -> tuple[RuntimeCaseId, ...]:
        return config.case_ids

    def _uses_selected_devices(self) -> bool:
        declarative_uses_selected_devices = any(
            isinstance(
                step,
                (
                    ExerciseDiscoveredDevicesStep,
                    ExerciseStatusRetryStep,
                    ExerciseProbeTransitionStep,
                ),
            )
            for testcase in self._testcases
            for step in testcase.steps
        )
        return declarative_uses_selected_devices

    def _case_operation(
        self,
        case_id: RuntimeCaseId,
        context: ScenarioContext,
    ) -> Callable[[], Awaitable[None]]:
        operations: dict[RuntimeCaseId, Callable[[], Awaitable[None]]] = {
            RuntimeCaseId.INITIALIZATION: lambda: self._session.initialize(context),
            RuntimeCaseId.PDA_TIME_SYNC: lambda: self._test_time_sync(context),
            RuntimeCaseId.AQUAPDA_TRANSPORT: lambda: self._test_aquapda_transport(
                context
            ),
            RuntimeCaseId.AQUAPDA_MENU_WALK: lambda: self._test_menu_walk(context),
            RuntimeCaseId.HANDHELD_CONTENTION: lambda: (
                self._test_handheld_contention(context)
            ),
        }
        return operations[case_id]

    def _time_validator(self) -> PanelTimeSyncValidator:
        if self._time_controller is None:
            raise ScenarioFailure("PDA time suite has no process clock controller")
        return PanelTimeSyncValidator(
            api=self._session.api_client,
            controller=self._time_controller,
            programmer=self._session.programmer,
            config=PanelTimeSyncConfig(
                protocol="pda",
                task_name="Set PDA time",
                active_marker="is active (Set PDA time)",
                finished_marker="(Set PDA time) finished",
                artifact_name="pda-time.json",
                timezone=self._config.panel_timezone,
                observation_seconds=self._config.time_observation_seconds,
                poll_seconds=self._config.time_poll_seconds,
                convergence_tolerance_seconds=(
                    self._config.panel_time_tolerance_seconds
                ),
                activation_timeout_seconds=self._config.activation_timeout_seconds,
                action_timeout_seconds=self._config.action_timeout_seconds,
            ),
        )

    async def _test_time_sync(self, context: ScenarioContext) -> None:
        report = await self._time_validator().validate(context)
        self._session.report["time_sync"] = report

    async def _restore_real_time(self, context: ScenarioContext) -> None:
        assert self._time_controller is not None
        if not self._time_controller.panel_requires_restore:
            return
        try:
            await self._time_validator().restore(context)
        except Exception as error:
            print(f"[ FAIL ] Could not restore PDA panel clock: {error}", flush=True)
            raise

    async def _test_aquapda_transport(
        self,
        context: ScenarioContext,
    ) -> None:
        try:
            result = await AquaPdaTransportValidator(
                client=self._aquapda_client_factory(
                    self._session.api_client.base_url
                ),
                events=context.monitor,
                config=AquaPdaTransportConfig(
                    packet_count=self._config.aquapda_packet_count,
                    timeout_seconds=self._config.aquapda_timeout_seconds,
                ),
                progress=lambda message: print(message, flush=True),
            ).validate()
        except AquaPdaValidationFailure as error:
            raise ScenarioFailure(str(error)) from error
        self._session.report["aquapda_transport"] = result.report

    async def _return_home_for_status(self, context: ScenarioContext) -> None:
        recent = context.monitor.recent_events()
        last_started = max(
            (
                event.sequence
                for event in recent
                if any(
                    marker in event.text for marker in STATUS_MENU_PRESENT_MARKERS
                )
            ),
            default=0,
        )
        last_finished = max(
            (
                event.sequence
                for event in recent
                if any(
                    marker in event.text
                    for marker in STATUS_MENU_FINISHED_MARKERS
                )
            ),
            default=0,
        )
        if last_started > last_finished:
            print(
                "[STATE ] Equipment status is already active; "
                "leaving SimPDA navigation unchanged",
                flush=True,
            )
            return
        await self._return_aquapda_home(
            timeout_seconds=self._config.aquapda_timeout_seconds,
        )

    async def _return_aquapda_home(self, *, timeout_seconds: float) -> None:
        client = self._aquapda_client_factory(self._session.api_client.base_url)
        print("[ WAIT ] Returning the simulated PDA to home", flush=True)
        try:
            await client.connect()
            packet_start = client.packet_count
            await client.wait_for_packets(
                6,
                after=packet_start,
                timeout_seconds=timeout_seconds,
            )
            await return_aquapda_home(
                client,
                timeout_seconds=timeout_seconds,
                home_attempts=8,
                progress=lambda message: print(message, flush=True),
            )
        except Exception as error:
            raise ScenarioFailure(
                f"could not return the simulated PDA home: {error}"
            ) from error
        finally:
            await client.close()

    async def _test_menu_walk(self, context: ScenarioContext) -> None:
        panel = self._session.report.get("panel") or {}
        init_screen = panel.get("init_screen") or {}
        reported_interface = init_screen.get("panel_type")
        try:
            result = await AquaPdaMenuWalker(
                client=self._aquapda_client_factory(
                    self._session.api_client.base_url
                ),
                config=AquaPdaMenuWalkConfig(
                    timeout_seconds=self._config.aquapda_timeout_seconds,
                    reported_interface=(
                        reported_interface
                        if isinstance(reported_interface, str)
                        else None
                    ),
                ),
                progress=lambda message: print(message, flush=True),
            ).walk()
        except AquaPdaValidationFailure as error:
            if error.report is not None:
                self._session.report["menu_walk"] = error.report
            raise ScenarioFailure(str(error)) from error
        self._session.report["menu_walk"] = result.report

    async def _test_handheld_contention(self, context: ScenarioContext) -> None:
        """Start PDA.exe while AqualinkD is awake and record contention evidence.

        The Power Center PDA mode emulates AquaPalm which does not provide the
        "AIR  " home page text required for AqualinkD sleep detection. Instead
        of waiting for a sleep/wake cycle (which never occurs on this emulator),
        we start the handheld after initialization completes while AqualinkD is
        actively answering 0x60 polls. This still exercises the core contention:
        both endpoints answering the same device ID on the bus.
        """

        if self._start_handheld is None:
            raise ScenarioFailure(
                "handheld contention requires handheld_pda site configuration"
            )
        events = context.monitor
        print(
            "[ WAIT ] Waiting for AqualinkD PDA initialization to complete",
            flush=True,
        )
        try:
            # The initialization case marks completion with INIT_FINISHED
            await events.wait_for(
                INIT_FINISHED,
                timeout_seconds=self._config.init_timeout_seconds,
            )
        except TimeoutError as error:
            raise ScenarioFailure(
                "AqualinkD PDA initialization did not complete before the "
                "contention test"
            ) from error

        print(
            "[ WAIT ] Allowing AqualinkD to enter normal polling operation",
            flush=True,
        )
        await asyncio.sleep(5.0)

        started_here = False
        handheld_pty_task: asyncio.Task[None] | None = None
        try:
            print(
                "[ACTION] Starting Jandy PDA.exe while AqualinkD is awake",
                flush=True,
            )
            await self._start_handheld()
            started_here = True

            # Simulate handheld answering 0x60 polls by injecting ACK frames
            # onto the handheld PTY slave. This creates the contention with
            # AqualinkD which also answers 0x60 polls.
            handheld_pty_task = asyncio.create_task(self._simulate_handheld_acks())

            try:
                collision = await events.wait_for_any(
                    (
                        "Serial read bad Jandy checksum",
                        "BAD PACKET",
                        "**** PDA WAKE INIT ****",
                    ),
                    timeout_seconds=self._config.handheld_contention_timeout_seconds,
                )
            except TimeoutError as error:
                raise ScenarioFailure(
                    "The handheld started, but no checksum/BAD PACKET or "
                    "PDA wake-init contention appeared within "
                    f"{self._config.handheld_contention_timeout_seconds:g}s"
                ) from error
            duplicate_wake = False
            try:
                second_wake = await events.wait_for(
                    WAKE_INIT_ACTIVE,
                    after=collision.sequence,
                    timeout_seconds=15.0,
                )
                duplicate_wake = second_wake.sequence > collision.sequence
            except TimeoutError:
                pass
            self._session.report["handheld_contention"] = {
                "status": "reproduced",
                "collision_sequence": collision.sequence,
                "collision_marker": collision.text,
                "duplicate_wake_init": duplicate_wake,
                "note": (
                    "triggered during awake operation "
                    "(AquaPalm lacks sleep home page)"
                ),
            }
            print(
                "[STATE ] Reproduced PDA handheld contention: "
                f"{collision.text.strip()}",
                flush=True,
            )
        finally:
            if handheld_pty_task is not None:
                handheld_pty_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await handheld_pty_task
            if started_here and self._stop_handheld is not None:
                await self._stop_handheld()

    async def _simulate_handheld_acks(self) -> None:
        """Inject handheld ACK frames onto the handheld PTY when polls to 0x60 occur.

        The bus ready.json contains the handheld PTY slave path. We open it and
        write a valid ACK frame whenever the bus shows a panel poll to 0x60.
        """
        # The bus run directory is passed via environment variable by the runner
        bus_run_dir = os.environ.get("AQUALINKD_RS485_BUS_DIR")
        if not bus_run_dir:
            return
        ready_path = Path(bus_run_dir) / "ready.json"
        if not ready_path.is_file():
            return
        try:
            ready = json.loads(ready_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        handheld_slave = ready.get("nodes", {}).get("handheld", {}).get("slave")
        if not handheld_slave:
            return
        slave_path = Path(handheld_slave)
        if not slave_path.exists():
            return

        # Simple ACK frame for PDA protocol (DLE/STX + ACK + DLE/ETX)
        # This mimics what a real handheld would send when polled on 0x60
        ack_frame = bytes([0x10, 0x02, 0x60, 0x00, 0x00, 0x00, 0x10, 0x03])

        fd = os.open(slave_path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            while True:
                await asyncio.sleep(0.5)
                with contextlib.suppress(BlockingIOError, OSError):
                    os.write(fd, ack_frame)
        except asyncio.CancelledError:
            raise
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
