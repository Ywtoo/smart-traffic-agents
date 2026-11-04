"""Regressões de segurança e índices de fase do controlador SMOS."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "simulacoes" / "rotas"))
from smos_agents import CentralAgent, FactoredState, LaneInfo, PhaseColor, PhaseDefinition, TrafficLightAgent


class AgentTests(unittest.TestCase):
    def setUp(self):
        # Fases verdes 0 e 3, como em redes que intercalam amarelo/vermelho.
        self.agent = TrafficLightAgent("tls", [
            PhaseDefinition(0, "avenida", ["a"], True, "Grr"),
            PhaseDefinition(3, "transversal", ["b"], False, "rGG"),
        ], {})
        self.traci = SimpleNamespace(trafficlight=Mock())
        self.central = CentralAgent({"tls": self.agent})
        self.agent.perceive = lambda _: FactoredState(
            "tls", self.agent.current_color, self.agent.current_phase_index,
            self.agent.time_in_current_state,
        )

    def states(self):
        return [c.args[1] for c in self.traci.trafficlight.setRedYellowGreenState.call_args_list]

    def test_command_cannot_bypass_minimum_green(self):
        self.agent.apply_command(3, self.traci)
        self.assertEqual(self.states(), [])
        self.assertFalse(self.agent.in_transition)

    def test_switch_has_yellow_clearance_and_target_green(self):
        self.agent.time_in_current_state = 10
        self.agent.apply_command(3, self.traci)
        self.agent.step(2, self.traci)
        self.assertEqual(self.states(), ["yrr"])
        self.agent.step(1, self.traci)
        self.assertEqual(self.states(), ["yrr", "rrr"])
        self.agent.step(1, self.traci)
        self.assertEqual(self.states(), ["yrr", "rrr", "rGG"])
        self.assertEqual(self.agent.current_phase_index, 3)
        self.assertEqual(self.agent.switch_count, 1)
        self.assertFalse(self.agent.in_transition)

    def test_network_clearance_duration_is_respected(self):
        self.agent.yellow_time = 5
        self.agent.all_red_time = 4
        self.agent.time_in_current_state = 10
        self.agent.apply_command(3, self.traci)
        for _ in range(4):
            self.agent.step(1, self.traci)
        self.assertEqual(self.states(), ["yrr"])
        self.agent.step(1, self.traci)
        for _ in range(3):
            self.agent.step(1, self.traci)
        self.assertEqual(self.states(), ["yrr", "rrr"])
        self.agent.step(1, self.traci)
        self.assertEqual(self.states()[-1], "rGG")

    def test_maximum_green_uses_real_next_phase_index(self):
        self.agent.time_in_current_state = 60
        self.assertEqual(self.central.decide_phase("tls", self.traci), 3)
        self.agent.current_phase_index = 3
        self.assertEqual(self.central.decide_phase("tls", self.traci), 0)

    def test_emergency_respects_minimum_green(self):
        self.agent.perceive = lambda _: FactoredState(
            "tls", PhaseColor.GREEN, 0, self.agent.time_in_current_state,
            emergency_present=True, emergency_lane_id="b",
        )
        self.assertEqual(self.central.decide_phase("tls", self.traci), 0)
        self.agent.time_in_current_state = 10
        self.assertEqual(self.central.decide_phase("tls", self.traci), 3)

    def test_fallback_uses_current_phase_metadata(self):
        self.agent.perceive = lambda _: FactoredState(
            "tls", PhaseColor.GREEN, self.agent.current_phase_index,
            self.agent.time_in_current_state, sensor_healthy=False,
        )
        self.agent.time_in_current_state = 44
        self.assertEqual(self.central.decide_phase("tls", self.traci), 0)
        self.agent.time_in_current_state = 45
        self.assertEqual(self.central.decide_phase("tls", self.traci), 3)
        self.agent.current_phase_index = 3
        self.agent.time_in_current_state = 25
        self.assertEqual(self.central.decide_phase("tls", self.traci), 0)

    def test_transition_target_cannot_change_during_yellow(self):
        self.agent.time_in_current_state = 10
        self.agent.apply_command(3, self.traci)
        self.agent.apply_command(0, self.traci)
        self.central.step(1, self.traci)
        self.assertEqual(self.agent.target_phase_index, 3)
        self.assertEqual(self.states(), ["yrr"])

    def test_perception_counts_vehicle_and_pedestrian_wait_on_correct_lane(self):
        self.agent.lanes = {"a": LaneInfo("a", 100)}
        conexao = SimpleNamespace(
            lane=Mock(spec=["getLastStepVehicleIDs", "getEdgeID"]),
            edge=Mock(spec=["getLastStepPersonIDs"]),
            person=Mock(spec=["getLaneID", "getSpeed", "getWaitingTime"]),
            vehicle=Mock(spec=["getSpeed", "getWaitingTime", "getVehicleClass", "getTypeID"]),
        )
        conexao.lane.getLastStepVehicleIDs.return_value = ["ambulancia_1"]
        conexao.lane.getEdgeID.return_value = "edge_a"
        conexao.vehicle.getSpeed.return_value = 0
        conexao.vehicle.getWaitingTime.return_value = 7
        conexao.vehicle.getVehicleClass.return_value = "emergency"
        conexao.vehicle.getTypeID.return_value = "passenger"
        conexao.edge.getLastStepPersonIDs.return_value = ["ped_a", "ped_b"]
        conexao.person.getLaneID.side_effect = lambda pid: "a" if pid == "ped_a" else "b"
        conexao.person.getSpeed.return_value = 0
        conexao.person.getWaitingTime.return_value = 4
        estado = TrafficLightAgent.perceive(self.agent, conexao)
        self.assertEqual(estado.waiting_times, {"a": 11})
        self.assertTrue(estado.emergency_present)
        self.assertEqual(estado.emergency_lane_id, "a")
        conexao.edge.getLastStepPersonIDs.assert_called_once_with("edge_a")


if __name__ == "__main__":
    unittest.main()
