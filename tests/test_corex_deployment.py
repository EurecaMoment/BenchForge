from dataclasses import replace
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import sys
import pytest

if sys.platform != "linux":
    pytest.skip("Tianshu deployment requires Linux system calls", allow_module_level=True)

from server.deploy.corex_capacity import active_card_assignments, inspect_worker, unit_properties
from server.deploy.corex_resources import Snapshot, idle_cards, recent_snapshots
from server.deploy.isaac_fleet import Router, pb


def sample(stamp, *, idle=(15,), unavailable=()):
    cards = [[i, 6 if i in idle else 1100, 0] for i in range(16) if i not in unavailable]
    return {"t": stamp, "cards": cards, "unavailable": list(unavailable)}


class ResourcesTests(unittest.TestCase):
    def test_idle_requires_three_fresh_samples_and_no_assignment(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "sampler.jsonl"
            rows = [sample(90), sample(95), sample(100, unavailable=(11,))]
            rows[0].pop("unavailable")
            path.write_text("".join(json.dumps(row) + "\n" for row in rows) + '{"t":101')
            history = recent_snapshots(path, 101)
            self.assertEqual(history[0].unavailable, {11})
            self.assertEqual(idle_cards({"gpu1": history}), [("gpu1", 15)])
            self.assertEqual(idle_cards({"gpu1": history}, [("gpu1", 15)]), [])
            self.assertEqual(recent_snapshots(path, 125), [])
            path.write_text("".join(json.dumps(row) + "\n" for row in rows) + '{"t":101,"error":"probe failed"}\n')
            self.assertEqual(recent_snapshots(path, 101), [])


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.repository = patch("server.deploy.isaac_fleet.REPO", self.root / "isaac")
        self.repository.start()
        self.inventory = self.root / "gpu2" / "inventory.json"
        self.inventory.parent.mkdir()
        self.entries = [
            dict(name="primary", host="gpu2", port=18500, gpu=4, scene_port=18324),
            dict(name="peer", host="gpu2", port=18516, gpu=6, scene_port=18379),
            dict(name="other", host="gpu1", port=19500, gpu=4),
        ]
        self.inventory.write_text(json.dumps(self.entries))
        for host in ("242", "243"):
            (self.root / host).mkdir()
            (self.root / host / "gpus.json").write_text('{"4":{"uuid":"default"},"13":{"uuid":"relocated"}}')
        self.router = Router(self.inventory, Mock(), self.root, dry_run=True)
        for node in self.router.nodes:
            node.status = pb.HealthResponse(status="ready", gpu_uuid="relocated")
        self.primary, self.peer, self.other = self.router.nodes
        self.primary.scene_status = {"status": "ready", "physical_gpu": 10, "queue_depth": 0}
        self.peer.scene_status = {"status": "ready", "physical_gpu": 10, "queue_depth": 0, "active_job": "busy"}

    async def asyncTearDown(self):
        for node in self.router.nodes:
            await node.channel.close()
        self.router.db.close()
        self.repository.stop()
        self.directory.cleanup()

    async def test_physical_group_load_and_unavailable_card_preserve_affinity(self):
        self.assertEqual(self.router.device(self.other), ("gpu1", 13))
        self.assertIs(await self.router.select(None), self.other)
        self.router.snapshots = {"gpu1": [Snapshot(100, {}, {13})]}
        self.assertIs(await self.router.select(None), self.primary)
        self.primary.sessions.parent.mkdir(parents=True)
        (self.primary.sessions.parent / ".drain-new-sessions").touch()
        self.assertIs(await self.router.select(None, upload=True), self.peer)
        self.router.remember("submission", "original-request", self.other)
        request = SimpleNamespace(request_id="original-request", WhichOneof=lambda name: None)
        async def relay(node, *args):
            self.assertIs(node, self.other)
            self.assertEqual(node.inflight_mutations, 1)
            return SimpleNamespace(id="original-job")
        self.router.relay = AsyncMock(side_effect=relay)
        await self.router.SubmitJob(request, None)
        self.assertIs(self.router.lookup("job", "original-job"), self.other)
        self.assertEqual(self.other.inflight_mutations, 0)

    async def test_hybrid_scene_import_is_placed_before_retained_state_exists(self):
        self.peer.scene_status.update(hybrid_render_ready=True, hybrid_queue_ready=True)
        request = pb.SubmitJobRequest(request_id='new-hybrid-scene')
        request.native_task.extension.operation = 'asset.import'
        request.native_task.extension.arguments.update({'path': '/World/Scene'})
        context = Mock(invocation_metadata=Mock(return_value=(('x-benchforge-scene-placement', 'hybrid'),)))
        self.router.relay = AsyncMock(return_value=SimpleNamespace(id='hybrid-job'))
        await self.router.SubmitJob(request, context)
        self.assertIs(self.router.lookup('job', 'hybrid-job'), self.peer)
        self.assertIs(self.router.relay.await_args.args[0], self.peer)

    async def test_capability_placement_avoids_older_scene_workers(self):
        self.peer.scene_status.update(retained_joint_control=True, gateway_retained_interaction=True)
        self.primary.scene_status.update(sensor_history=True, gateway_sensor_history=True, retained_joint_control=True)
        self.primary.scene_status.update(gateway_retained_control=True)
        self.peer.scene_status.update(retained_control=True, gateway_retained_control=True)
        self.primary.scene_status.update(retained_multi_room=True, gateway_retained_multi_room=True,
                                         retained_imu=True)
        self.peer.scene_status.update(retained_multi_room=True, gateway_retained_multi_room=True,
                                      retained_imu=True, gateway_retained_imu=True)
        self.router.relay = AsyncMock()
        for capability, target in [('retained_interaction', self.peer), ('retained_control', self.peer),
                                   ('sensor_history', self.primary), ('retained_imu', self.peer)]:
            request = pb.SubmitJobRequest(request_id=capability)
            request.native_task.extension.operation = 'asset.import'
            request.native_task.extension.arguments.update({'path': '/World/Scene'})
            context = Mock(invocation_metadata=Mock(return_value=(('x-benchforge-scene-placement', capability),)))
            self.router.relay.return_value = SimpleNamespace(id=capability + '-job')
            await self.router.SubmitJob(request, context)
            self.assertIs(self.router.lookup('job', capability + '-job'), target)

    async def test_full_fleet_health_metadata_fits_grpc_budget(self):
        self.router.nodes = [replace(self.primary, port=18500 + index) for index in range(32)]
        context = Mock(send_initial_metadata=AsyncMock())
        response = await self.router.Health(pb.HealthRequest(), context)
        metadata = dict(context.send_initial_metadata.await_args.args[0])
        payload = metadata['x-benchforge-fleet-runtime-gzip-bin']
        self.assertEqual(response.status, 'ready')
        self.assertLess(len(payload), 6000)
        self.assertEqual(len(json.loads(gzip.decompress(payload))['workers']), 32)

    async def test_unavailable_renderer_blocks_new_placements_and_keeps_job_owner(self):
        self.router.remember("job", "retained", self.primary)
        self.primary.scene_status["compute_ready"] = False
        self.peer.scene_status.update(compute_ready=True, gpu_quarantined=True)
        self.assertEqual(self.router.placements(), [self.other])
        self.assertIs(await self.router.route_job("retained", None), self.primary)

    async def test_parked_route_stores_demand_for_an_owned_submission(self):
        from server.deploy.corex_resources import pending_isaac, recent_isaac_request

        registry = self.inventory.parent.parent
        marker = pending_isaac(registry, self.primary.host, self.primary.port)
        marker.touch()
        self.router.remember("submission", "follow-up", self.primary)
        context = Mock(abort=AsyncMock(side_effect=RuntimeError("draining")))
        request = SimpleNamespace(request_id="follow-up", WhichOneof=lambda _: None)
        with self.assertRaisesRegex(RuntimeError, "draining"):
            await self.router.SubmitJob(request, context)
        self.assertTrue(recent_isaac_request(registry, self.primary.host, self.primary.port))

    async def test_inventory_adds_channels_without_rebinding_owned_jobs(self):
        self.router.remember("job", "retained", self.primary)
        extra = dict(name="spare", host="gpu1", port=19400, gpu=15)
        self.inventory.write_text(json.dumps([*self.entries, extra]))
        self.router.reload_inventory()
        self.assertEqual(len(self.router.nodes), 4)
        self.assertIs(self.router.lookup("job", "retained"), self.primary)
        self.inventory.write_text(json.dumps([*self.entries[1:], extra]))
        with self.assertRaisesRegex(ValueError, "retain its logical identity"):
            self.router.reload_inventory()
        self.assertEqual(len(self.router.nodes), 4)
        self.assertIs(self.router.lookup("job", "retained"), self.primary)



class LoanStageTests(unittest.TestCase):
    def test_gateway_retains_native_receipts_and_respects_explicit_capacity(self):
        from server.deploy.corex_worker import cpu_environment

        option = 'A100SIM_GRPC_RETAINED_JOBS'
        gateway = {'argv': ['/env/python', '-m', 'a100sim.rpc.server'], 'env': {}}
        self.assertEqual(cpu_environment(gateway)[option], '16384')
        self.assertNotIn(option, gateway['env'])
        gateway['env'][option] = '8192'
        self.assertEqual(cpu_environment(gateway)[option], '8192')
        self.assertNotIn(option, cpu_environment({'argv': ['worker'], 'env': {}}))

    def test_recipient_specs_use_distinct_host_state_and_match_enrollment_ports(self):
        from server.deploy.corex_stage_gpu0 import Loan, PROTOTYPE_PORTS, ROLES, isaac_specs

        with TemporaryDirectory() as directory:
            repo = Path(directory)
            registry = repo / "registry"
            prototype = registry / "gpu1"
            prototype.mkdir(parents=True)
            isaac = repo / "third_party/IsaacSim4A100"
            state = isaac / "state/tianshu/gpu1/gpu-15"
            env = {
                "A100SIM_STATE_ROOT": str(state),
                "A100SIM_GRPC_LISTEN": "127.0.0.1:8046",
                "A100SIM_GRPC_GENERIC_URL": "http://127.0.0.1:18410",
                "A100SIM_SCENE_URL": "http://127.0.0.1:18411",
                "A100SIM_PREVIEW_URL": "http://127.0.0.1:18412",
                "BENCHFORGE_ISAAC_DRAIN": "old-gate",
            }
            for role in ROLES:
                argv = ["python", "-m", role]
                if role != "gateway":
                    argv.extend(["--output", str(state / role), "--port", str(PROTOTYPE_PORTS[role])])
                spec = {"gpu": 15, "cwd": str(isaac), "env": env, "argv": argv}
                (prototype / f"isaac-fleet-15-{role}.json").write_text(json.dumps(spec))
            for host, offset in (("gpu1", 1000), ("gpu2", 0)):
                with self.subTest(host=host):
                    loan = Loan(host, 8)
                    specs = isaac_specs(repo, registry, loan, "GPU-test", "00000000:a7:00.0")
                    record = loan.record()
                    self.assertEqual(record["port"], 18608 + offset)
                    self.assertEqual(record["scene_port"], 18824 + offset)
                    self.assertEqual(record["donor"]["port"], 19408 + offset)
                    for role in ROLES:
                        spec = specs[loan.isaac_name(role)]
                        self.assertEqual(spec["gpu"], 8)
                        self.assertEqual(spec["env"]["A100SIM_STATE_ROOT"], str(loan.state(repo)))
                        self.assertEqual(spec["env"]["A100SIM_SCENE_URL"], "http://127.0.0.1:18824")
                        self.assertEqual(spec["port"], loan.ports[role])
                        self.assertEqual(spec["gpu_access"], role != "gateway")
                        if role == "gateway":
                            marker = registry / host / f"pending-isaac-{record['port']}"
                            self.assertEqual(spec["env"]["BENCHFORGE_ISAAC_DRAIN"], str(marker))
                        else:
                            self.assertNotIn("BENCHFORGE_ISAAC_DRAIN", spec["env"])
                            self.assertEqual(spec["argv"][-1], str(spec["port"]))

    def test_legacy_preflight_rejects_a_compute_process_from_another_unit(self):
        from server.deploy.corex_stage_gpu0 import Loan, verify_donor_processes

        group = "/expected/trellis"
        loan = Loan("gpu1", 5)
        subject = "server.deploy.corex_stage_gpu0"
        with (
            patch(f"{subject}.command", side_effect=["42", group, "127.0.0.1:19405 users:((pid=42,fd=4))"]),
            patch(f"{subject}.ixsmi", return_value="GPU-a, 44\nGPU-a, 45"),
            patch(f"{subject}.unit_process", side_effect=[Mock(), Mock(), ValueError("Foreign process")]) as check,
        ):
            with self.assertRaisesRegex(ValueError, "Foreign process"):
                verify_donor_processes(loan, "GPU-a", loan.legacy_unit, system=False)
            self.assertEqual([call.args for call in check.call_args_list], [(42, group), (44, group), (45, group)])


class WorkerCapacityTests(unittest.TestCase):
    def test_systemd_device_allow_is_reported_as_multiple_properties(self):
        output = """DeviceAllow=/dev/itrctl rw
DeviceAllow=/dev/itrlink rw
DeviceAllow=/dev/iluvatar15 rw"""
        with patch("server.deploy.corex_capacity.system", return_value=output):
            props = unit_properties("unit")
        self.assertEqual(props["DeviceAllow"].split()[::2], ["/dev/itrctl", "/dev/itrlink", "/dev/iluvatar15"])

    def test_telemetry_device_access_does_not_claim_cards(self):
        services = "\n".join((
            "benchforge-corex-telemetry.service loaded active running CoreX metrics",
            "benchforge-corex-model.service loaded active running CoreX worker",
            "unrelated.service loaded active running Other workload",
        ))
        rules = "/dev/iluvatar4 rw\n\n/dev/iluvatar10 rw"
        with patch("server.deploy.corex_capacity.system", side_effect=[services, rules]) as system:
            self.assertEqual(active_card_assignments(), {4, 10})
        system.assert_called_with("show", "benchforge-corex-model.service", "unrelated.service",
                                  "--property=DeviceAllow", "--value")

    def test_active_assignment_and_live_process_both_block_worker_activation(self):
        spec = {"gpu": 15, "pci": "00000000:F2:00.0"}
        with patch("server.deploy.corex_capacity.authorized_worker", return_value="inactive"), \
             patch("server.deploy.corex_capacity.active_card_assignments", return_value={15}) as assigned, \
             patch("server.deploy.corex_capacity.fleet_snapshots"), \
             patch("server.deploy.corex_capacity.idle_cards", return_value=[("gpu1", 15)]), \
             patch("server.deploy.corex_capacity.device_properties", return_value=("00000000:F2:00.0", 6, 0, 1)) as device:
            args = ("unit", Path("/worker"), spec, Path("/resources"), "gpu1")
            self.assertEqual(inspect_worker(*args)["status"], "assigned")
            device.assert_not_called()
            assigned.return_value = set()
            self.assertEqual(inspect_worker(*args)["status"], "occupied")
            device.return_value = ("00000000:F2:00.0", 6, 0, 0)
            self.assertEqual(inspect_worker(*args)["status"], "eligible")


class AutoscaleTests(unittest.TestCase):
    def test_only_sustained_backlog_and_exact_idle_registered_routes_are_selected(self):
        from server.deploy.corex_autoscale import Standby, pressure, select_standbys

        def standby(family, gpu, port):
            return Standby(family, "gpu2", gpu, port, f"unit-{gpu}", Path(f"spec-{gpu}"), ())

        isaac = standby("isaac", 4, 19000)
        flux = standby("flux", 5, 19001)
        unannounced = standby("flux", 7, 19002)
        families = {
            "isaac": {"pressure": 6, "streak": 3, "standby_routes": [["gpu2", 4, 19000]]},
            "flux": {"pressure": 9, "streak": 2, "standby_routes": [["gpu2", 5, 19001]]},
        }
        idle = [("gpu2", 4), ("gpu2", 5), ("gpu2", 7)]
        self.assertEqual(select_standbys([flux, isaac, unannounced], "gpu2", idle, families), [isaac])
        families["flux"]["streak"] = 3
        self.assertEqual(select_standbys([flux, isaac, unannounced], "gpu2", idle, families), [flux, isaac])
        self.assertEqual(select_standbys([flux, isaac, unannounced], "gpu2", idle[2:], families), [])
        workers = [{"accepting_placement": True, "demand": 1},
                   {"accepting_placement": True, "demand": 0}]
        self.assertEqual(pressure(workers), 0)
        self.assertEqual(pressure(workers, waiting=3), 4)

    def test_admission_calls_local_verification_and_respects_per_card_cooldown(self):
        from server.deploy.corex_autoscale import Admission, Standby

        registry = Path("/registry")
        resources = Path("/resources")
        spec = Path("/registry/gpu2/worker.json")
        standby = Standby("isaac", "gpu2", 4, 19000, "unit", spec, ())
        families = {"isaac": {"pressure": 8, "streak": 3, "standby_routes": [["gpu2", 4, 19000]]}}
        admission = Admission("gpu2", registry, resources, Path("/signal"))
        target = "server.deploy.corex_autoscale"
        with patch(target + ".fleet_snapshots"), \
             patch(target + ".idle_cards", return_value=[("gpu2", 4)]), \
             patch(target + ".read_signal", return_value=families), \
             patch(target + ".read_standbys", return_value=[standby]), \
             patch(target + ".worker_capacity", return_value={"status": "started"}) as launch:
            self.assertEqual(admission.run(dry_run=True)["eligible_standbys"], ["unit"])
            launch.assert_not_called()
            admission.run()
            admission.run()
            launch.assert_called_once_with("unit", spec, resources, start=True, companions=(), expected_gpu=4)

    def test_blocked_return_does_not_starve_an_idle_standby(self):
        from server.deploy.corex_autoscale import Admission, Donor, Standby

        registry, resources = Path('/registry'), Path('/resources')
        standby = Standby('isaac', 'gpu2', 4, 19004, 'standby', registry / 'standby.json', ())
        loan = Standby('isaac', 'gpu2', 5, 19005, 'loan', registry / 'loan.json', (),
                       donor=Donor('trellis', registry / 'trellis.json', 19405))
        admission = Admission('gpu2', registry, resources, Path('/signal'))
        target = 'server.deploy.corex_autoscale'
        with (
            patch(target + '.fleet_snapshots'),
            patch(target + '.idle_cards', return_value=[('gpu2', 4)]),
            patch(target + '.read_signal', return_value={}),
            patch(target + '.read_standbys', return_value=[standby, loan]),
            patch(target + '.select_standbys', return_value=[standby]),
            patch(target + '.select_returns', return_value=[loan]),
            patch(target + '.give_back', side_effect=BlockingIOError),
            patch(target + '.worker_capacity', return_value={'status': 'started'}) as launch,
        ):
            admission.run()
            launch.assert_called_once_with('standby', standby.spec, resources, start=True,
                                           companions=(), expected_gpu=4)

    def test_isaac_pressure_includes_queues_on_unready_gateways(self):
        from server.deploy.corex_autoscale import isaac_demand

        workers = [
            {"device": ["gpu2", 4], "registered_device": ["gpu2", 6], "port": 18516,
             "demand": 3, "queued": 3, "accepting_placement": False},
            {"device": ["gpu1", 4], "registered_device": ["gpu1", 4], "port": 19500,
             "demand": 0, "queued": 0, "accepting_placement": True, "physical_ready": True},
            {"device": ["gpu2", 8], "registered_device": ["gpu2", 8], "port": 18608,
             "demand": None, "queued": 0, "accepting_placement": False},
        ]
        with patch("server.deploy.corex_autoscale.subprocess.check_output",
                   return_value=json.dumps({"workers": workers})):
            result = isaac_demand("python3", Path("inventory"), Path("fleet"))
        self.assertEqual(result["pressure"], 3)
        self.assertEqual(result["device_demand"], [["gpu2", 4, 3]])
        self.assertEqual(result["standby_routes"], [["gpu2", 8, 18608]])

    def test_model_selection_accounts_for_isaac_load_on_shared_physical_card(self):
        from server.deploy.model_pool import Pool, Worker

        first = Worker("242", 4, 19310, "flux", "key", ready=True)
        second = Worker("243", 4, 19311, "flux", "key", ready=True)
        pool = Pool({"flux": [first, second]}, ":memory:", None, None)
        self.addCleanup(pool.db.close)
        pool.snapshots = {"gpu2": [Snapshot(10, {4: (100, 0)}, set())],
                          "gpu1": [Snapshot(10, {4: (100, 0)}, set())]}
        self.assertIs(pool.choose("flux", capacity=True), first)
        pool.isaac_demand = {("gpu2", 4): 4}
        self.assertIs(pool.choose("flux", capacity=True), second)
        self.assertIs(pool.acquire("flux", first.port, queue=True, mutation=False), first)


class HistoricalTrellisTests(unittest.TestCase):
    def test_owned_generation_metadata_and_glb_can_be_read_with_no_gpu_listener(self):
        from http.client import HTTPConnection
        from threading import Thread

        from server.deploy.corex_resources import drain_marker, trellis_output_root
        from server.deploy.model_pool import Handler, Pool, PoolServer, Worker

        with TemporaryDirectory() as directory:
            root = Path(directory)
            fleet = root / "runtime" / "gpu-fleet"
            registry = root / "registry"
            worker = Worker("242", 8, 19408, "trellis", "worker-key")
            gate = drain_marker(registry, "gpu2", worker.port)
            gate.parent.mkdir(parents=True)
            gate.touch()
            output = trellis_output_root(fleet, worker.host, worker.gpu)
            identity = "a" * 32
            job_id = "objgen_" + identity
            file_id = "file_" + identity
            job = output / job_id
            (job / "output").mkdir(parents=True)
            receipt = {"id": job_id, "status": "completed", "completed_at": 42,
                       "response_format": "url", "data": [{"file_id": file_id}]}
            (job / "job.json").write_text(json.dumps(receipt))
            binary = b"stored GLB fixture"
            (job / "output" / "object.glb").write_bytes(binary)
            interrupted = output / ("objgen_" + "b" * 32)
            interrupted.mkdir()
            unfinished = json.dumps({"id": interrupted.name, "status": "queued"})
            (interrupted / "job.json").write_text(unfinished)
            healthy = Worker("242", 9, 19409, "trellis", "worker-key", ready=True)
            pool = Pool({"trellis": [worker, healthy]}, ":memory:", None, registry, fleet=fleet)
            pool.snapshots = {"gpu2": [Snapshot(10, {9: (100, 0)}, set())]}
            self.addCleanup(pool.db.close)
            pool.remember(worker, [job_id, file_id])
            with PoolServer(("127.0.0.1", 0), Handler) as server:
                server.family, server.pool = "trellis", pool
                server.fleet, server.key = fleet, "pool-key"
                listener = Thread(target=server.serve_forever, daemon=True)
                listener.start()

                def request(method, path, body=None):
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    try:
                        connection.request(method, path, body=body,
                                           headers={"Authorization": "Bearer pool-key",
                                                    "Content-Type": "application/json"})
                        response = connection.getresponse()
                        return response.status, response.read()
                    finally:
                        connection.close()

                try:
                    result = request("GET", f"/v1/objects/generations/{job_id}")
                    self.assertEqual((result[0], json.loads(result[1])), (200, receipt))
                    metadata = request("GET", f"/v1/files/{file_id}")
                    self.assertEqual((metadata[0], json.loads(metadata[1])["bytes"]), (200, len(binary)))
                    self.assertEqual(request("GET", f"/v1/files/{file_id}/content"), (200, binary))
                    self.assertEqual(request("POST", "/v1/objects/texturings",
                                             json.dumps({"mesh_file_id": file_id}))[0], 503)
                    self.assertEqual((interrupted / "job.json").read_text(), unfinished)
                finally:
                    server.shutdown()
                    listener.join(3)


class TransferTests(unittest.TestCase):
    def test_isaac_preferred_elastic_card_does_not_return_when_idle(self):
        from server.deploy.corex_autoscale import Donor, Standby, select_returns, select_donors, can_lend
        from server.deploy.corex_resources import drain_marker

        with TemporaryDirectory() as directory:
            registry = Path(directory)
            local = registry / "gpu2"
            local.mkdir()
            donor = Donor("trellis", local / "trellis.json", 19408)
            worker = Standby("isaac", "gpu2", 8, 18608, "target", local / "isaac.json", (),
                             donor, preferred_family="isaac")
            marker = drain_marker(registry, worker.host, donor.port)
            marker.touch()
            families = {"isaac": {"quiet_streak": 10, "idle_routes": [["gpu2", 8, 18608]], "streak": 0},
                        "trellis": {"pressure": 0, "streak": 0, "quiet_streak": 8}}
            self.assertEqual(select_returns([worker], worker.host, registry, families), [])
            families["trellis"]["streak"] = 3
            self.assertEqual(select_returns([worker], worker.host, registry, families), [worker])
            families["isaac"]["standby_routes"] = [["gpu2", 8, 18608]]
            families["trellis"].update(streak=0, idle_routes=[["gpu2", 8, 19408], ["gpu2", 0, 19400]],
                                       history_routes=[["gpu2", 8, 19408]])
            self.assertEqual(select_donors([worker], worker.host, families), [worker])
            families["trellis"]["idle_routes"].pop(0)
            self.assertTrue(can_lend(worker, families, require_donor_idle=False))
            from dataclasses import replace
            self.assertEqual(select_donors([replace(worker, preferred_family="trellis")], worker.host, families), [])

    def test_da_elastic_card_responds_to_da_pressure(self):
        from server.deploy.corex_autoscale import Donor, Standby, select_returns, select_donors
        from server.deploy.corex_resources import drain_marker

        with TemporaryDirectory() as directory:
            registry = Path(directory)
            local = registry / "gpu1"
            local.mkdir()
            donor = Donor("da", local / "da.json", 9045, "da")
            worker = Standby("isaac", "gpu1", 11, 19611, "target", local / "isaac.json", (),
                             donor, preferred_family="isaac")
            drain_marker(registry, worker.host, donor.port).touch()
            families = {"isaac": {"quiet_streak": 10, "streak": 0, "standby_routes": [["gpu1", 11, 19611]]},
                        "da": {"pressure": 1, "streak": 3, "quiet_streak": 0},
                        "trellis": {"streak": 0}}
            self.assertEqual(select_returns([worker], worker.host, registry, families), [worker])
            families["da"].update(pressure=0, streak=0, quiet_streak=8,
                                  idle_routes=[["gpu1", 11, 9045], ["gpu2", 11, 8045]])
            self.assertEqual(select_donors([worker], worker.host, families), [worker])

    def test_donor_requires_another_ready_idle_model_card(self):
        from server.deploy.corex_autoscale import Donor, Standby, select_donors

        donor = Donor("benchforge-corex-trellis-example.service", Path("trellis.json"), 19408)
        standby = Standby("isaac", "gpu2", 8, 18508, "target", Path("isaac.json"), (), donor)
        families = {"isaac": {"streak": 3, "standby_routes": [["gpu2", 8, 18508]]},
                    "trellis": {"pressure": 0, "waiting": 0,
                                "idle_routes": [["gpu2", 8, 19408], ["gpu1", 8, 20408]],
                                "unbound_routes": [], "history_routes": [["gpu2", 8, 19408]]}}
        self.assertEqual(select_donors([standby], "gpu2", families), [standby])
        families["trellis"]["idle_routes"].pop()
        self.assertEqual(select_donors([standby], "gpu2", families), [])
        families["trellis"]["idle_routes"].append(["gpu1", 8, 20408])
        families["trellis"]["history_routes"].clear()
        self.assertEqual(select_donors([standby], "gpu2", families), [])

    def test_paused_loan_is_reclaimed_even_with_active_isaac_pressure(self):
        from server.deploy.corex_autoscale import Donor, Standby, select_returns
        from server.deploy.corex_resources import drain_marker, paused_loan

        with TemporaryDirectory() as directory:
            registry = Path(directory)
            local = registry / "gpu1"
            local.mkdir()
            donor = Donor("trellis", local / "trellis.json", 20400)
            worker = Standby("isaac", "gpu1", 0, 19600, "target", local / "isaac.json", (), donor)
            drain_marker(registry, worker.host, donor.port).touch()
            families = {"isaac": {"pressure": 11, "streak": 3}, "trellis": {"pressure": 0, "streak": 0}}
            self.assertEqual(select_returns([worker], worker.host, registry, families), [])
            paused_loan(registry, worker.host, worker.port).touch()
            self.assertEqual(select_returns([worker], worker.host, registry, families), [worker])

    def test_handoff_drains_then_restores_donor_if_isaac_startup_fails(self):
        from server.deploy.corex_autoscale import Donor, Standby
        from server.deploy.corex_resources import drain_marker, pending_isaac
        from server.deploy.corex_transfer import handoff

        with TemporaryDirectory() as directory:
            registry = Path(directory)
            local = registry / "gpu2"
            local.mkdir()
            donor = Donor("benchforge-corex-trellis-example.service", local / "trellis.json", 19408)
            worker = Standby("isaac", "gpu2", 8, 18508, "gateway", local / "isaac.json",
                             (("compute", local / "compute.json"),), donor)
            model_gate = drain_marker(registry, worker.host, donor.port)
            isaac_gate = pending_isaac(registry, worker.host, worker.port)
            donor.spec.write_text(json.dumps({"gpu": 8, "pci": "0000:00:00.0", "port": 19408,
                                             "env": {"BENCHFORGE_MODEL_DRAIN": str(model_gate),
                                                     "FASTTRELLIS2_API_KEY": "test"},
                                             "argv": ["test"], "cwd": str(local)}))
            worker.spec.write_text(json.dumps({"gpu": 8, "pci": "0000:00:00.0", "gpu_access": False,
                                              "argv": ["test"], "cwd": str(local),
                                              "env": {"BENCHFORGE_ISAAC_DRAIN": str(isaac_gate)}}))
            worker.companions[0][1].write_text(json.dumps({"gpu": 8, "pci": "0000:00:00.0",
                                                         "argv": ["test"], "cwd": str(local)}))

            def drained(_, _output):
                self.assertTrue(model_gate.is_file())
                self.assertTrue(isaac_gate.is_file())
                return True

            target = "server.deploy.corex_transfer."
            with (
                patch(target + "socket.gethostname", return_value="gpu2"),
                patch(target + "authorized_worker", side_effect=["active", "inactive", "inactive"]),
                patch(target + "active_card_assignments", return_value=set()),
                patch(target + "trellis_drained", side_effect=drained),
                patch(target + "trellis_ready", return_value=True),
                patch(target + "inspect_worker", return_value={"status": "eligible"}),
                patch(target + "until", side_effect=lambda check, _: check()),
                patch(target + "change_units") as change_units,
            ):
                self.assertFalse(handoff(worker, registry, registry, lambda: False, lambda: True, lambda: True))
            self.assertEqual([tuple(call.args) for call in change_units.call_args_list],
                             [("start", [worker.unit]), ("stop", [donor.unit]), ("start", ["compute"]),
                              ("stop", ["compute"]), ("start", [donor.unit]), ("stop", [worker.unit])])
            self.assertFalse(model_gate.exists())
            self.assertFalse(isaac_gate.exists())


    def test_return_keeps_gateway_running_and_reopens_trellis(self):
        from server.deploy.corex_autoscale import Donor, Standby
        from server.deploy.corex_resources import drain_marker, pending_isaac
        from server.deploy.corex_transfer import give_back

        with TemporaryDirectory() as directory:
            registry = Path(directory)
            local = registry / "gpu2"
            local.mkdir()
            donor = Donor("trellis", local / "trellis.json", 19408)
            worker = Standby("isaac", "gpu2", 8, 18508, "gateway", local / "gateway.json",
                             (("compute", local / "compute.json"),), donor)
            model_gate = drain_marker(registry, worker.host, donor.port)
            isaac_gate = pending_isaac(registry, worker.host, worker.port)
            model_gate.touch()
            spec = {"gpu": 8, "pci": "0000:00:00.0", "argv": ["test"], "cwd": str(local)}
            donor.spec.write_text(json.dumps({**spec, "env": {"BENCHFORGE_MODEL_DRAIN": str(model_gate)}}))
            worker.spec.write_text(json.dumps({**spec, "gpu_access": False,
                                              "env": {"BENCHFORGE_ISAAC_DRAIN": str(isaac_gate)}}))
            worker.companions[0][1].write_text(json.dumps(spec))
            target = "server.deploy.corex_transfer."
            with (
                patch(target + "socket.gethostname", return_value="gpu2"),
                patch(target + "authorized_worker", side_effect=["active", "active", "inactive"]),
                patch(target + "active_card_assignments", return_value=set()),
                patch(target + "inspect_worker", return_value={"status": "eligible"}),
                patch(target + "until", side_effect=lambda check, _: check()),
                patch(target + "change_units") as change_units,
            ):
                self.assertTrue(give_back(worker, registry, registry, lambda: True,
                                          isaac_gate.is_file, lambda: True, lambda: True))
            self.assertEqual([tuple(call.args) for call in change_units.call_args_list],
                             [("stop", ["compute"]), ("start", [donor.unit])])
            self.assertFalse(model_gate.exists())
            self.assertTrue(isaac_gate.exists())


class EnrollmentTests(unittest.TestCase):
    def test_enrollment_adds_isaac_route_and_keeps_existing_identity(self):
        from server.deploy.corex_autoscale import read_standbys
        from server.deploy.corex_enroll import enroll
        from server.deploy.corex_routes import add_standby_routes

        with TemporaryDirectory() as directory:
            registry = Path(directory)
            local = registry / "gpu2"
            local.mkdir()
            inventory = [{"name": "primary", "host": "gpu2", "gpu": 4,
                          "port": 18500, "scene_port": 18324}]
            (local / "isaac-scheduler.json").write_text(json.dumps(inventory))
            unit = {"unit": "benchforge-corex-isaac-8.service", "spec": "isaac-8.json"}
            record = {"family": "isaac", "gpu": 8, "port": 18508, "scene_port": 18308, **unit}
            validation = "server.deploy.corex_enroll.validate_units"
            with patch(validation, return_value={}) as validate:
                self.assertEqual(enroll(registry, "gpu2", record)["status"], "validated")
                self.assertFalse((local / "autoscale.json").exists())
                self.assertEqual(enroll(registry, "gpu2", record, apply=True)["status"], "enrolled")
                self.assertEqual(validate.call_args.args[2]["scene_port"], 18308)
                self.assertEqual(enroll(registry, "gpu2", record, apply=True)["status"], "already_enrolled")
            added = add_standby_routes(inventory, read_standbys(registry))
            self.assertEqual(added[0], inventory[0])
            self.assertEqual(added[1]["name"], "corex-gpu2-8-18508")
            self.assertEqual(added[1]["gpu"], 8)

    def test_an_isaac_enrollment_cannot_rebind_a_live_route(self):
        from server.deploy.corex_autoscale import Standby
        from server.deploy.corex_routes import add_standby_routes

        entries = [{"name": "primary", "host": "gpu2", "gpu": 4,
                    "port": 18500, "scene_port": 18324}]
        standby = Standby("isaac", "gpu2", 8, 18500, "unit", Path("spec"), (), scene_port=18324)
        with self.assertRaisesRegex(ValueError, "cannot reuse"):
            add_standby_routes(entries, [standby])
