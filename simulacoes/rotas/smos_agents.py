"""
smos_agents.py - Módulo dos Agentes Inteligentes de Tráfego (UFS)
Sistema Multiagentes Para Otimização Semafórica (SMOS)

Contém EXCLUSIVAMENTE a implementação dos dois agentes:
1. TrafficLightAgent (Agente 1 - Semáforo Local / Reativo / Atuador)
2. CentralAgent (Agente 2 - Central Coordenadora / Heurística A* Adaptada)
"""

from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class PhaseColor(Enum):
    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


@dataclass
class LaneInfo:
    """Metadados de uma faixa do cruzamento no SUMO."""
    lane_id: str
    length: float  # Comprimento em metros
    is_arterial: bool = False  # True se pertencer à Av. Tancredo Neves
    destination_lane_id: Optional[str] = None  # Faixa seguinte para onde os carros vão
    avg_vehicle_length: float = 5.0  # Tamanho médio do carro (m)
    arrival_rate_lambda: float = 0.35  # Taxa média histórica (Poisson: veículos/s)
    destination_lane_ids: Tuple[str, ...] = ()


@dataclass
class PhaseDefinition:
    """Definição de uma fase semafórica do SUMO."""
    phase_index: int
    name: str
    active_lanes: List[str]  # Faixas que recebem verde nesta fase
    is_main_avenue: bool = False
    signal_state: str = ""  # Estado completo da fase original da rede (r/G/g).


@dataclass
class FactoredState:
    """
    Vetor de Percepção Fatorada (lido via TraCI a cada ciclo):
    - densidade (carros por setor)
    - tempo de espera acumulado
    - situação especial (emergência)
    - fase atual
    """
    intersection_id: str
    current_phase: PhaseColor
    current_phase_index: int
    elapsed_time_in_phase: float
    waiting_times: Dict[str, float] = field(default_factory=dict)
    vehicle_counts: Dict[str, int] = field(default_factory=dict)
    emergency_present: bool = False
    emergency_lane_id: Optional[str] = None
    sensor_healthy: bool = True  # Para suporte a Degradação Graciosa


# ==============================================================================
# AGENTE 1: AGENTE SEMÁFORO (Local / Reativo / Sensor e Atuador)
# ==============================================================================

class TrafficLightAgent:
    """
    Agente 1: Semáforo Local
    - Lê sensores locais no SUMO via TraCI (espera, filas, veículos de emergência);
    - Atua mudando as fases no SUMO quando comandado pela Central;
    - Garante as restrições de segurança do trabalho:
        * Verde mínimo: 10 segundos
        * Verde máximo: 60 segundos
        * Amarelo obrigatório: 3 segundos
    """

    def __init__(
        self,
        intersection_id: str,
        phases: List[PhaseDefinition],
        lanes: Dict[str, LaneInfo],
        min_green_time: float = 10.0,
        max_green_time: float = 60.0,
        yellow_time: float = 3.0,
        all_red_time: float = 1.0,
    ):
        self.intersection_id = intersection_id
        self.phases = phases
        self.lanes = lanes
        self.min_green_time = min_green_time
        self.max_green_time = max_green_time
        self.yellow_time = yellow_time
        self.all_red_time = all_red_time
        if not phases or any(not p.signal_state for p in phases):
            raise ValueError("As fases devem conter os estados reais da rede SUMO.")
        if len({p.phase_index for p in phases}) != len(phases):
            raise ValueError("Índices de fase duplicados.")
        if not 0 < min_green_time <= max_green_time or yellow_time <= 0 or all_red_time <= 0:
            raise ValueError("Tempos de verde, amarelo e vermelho inválidos.")

        self.current_phase_index = phases[0].phase_index
        self.current_color = PhaseColor.GREEN
        self.time_in_current_state = 0.0

        self.target_phase_index: Optional[int] = None
        self.in_transition = False
        self.sensor_online = True
        self.switch_count = 0
        self._lane_edges: Dict[str, str] = {}

    @property
    def current_phase(self) -> PhaseDefinition:
        return next(p for p in self.phases if p.phase_index == self.current_phase_index)

    def next_phase_index(self) -> int:
        position = self.phases.index(self.current_phase)
        return self.phases[(position + 1) % len(self.phases)].phase_index

    def initialize(self, traci: Any) -> None:
        """Mantém o verde sob controle TraCI, sem avanço automático do programa."""
        traci.trafficlight.setRedYellowGreenState(self.intersection_id, self.current_phase.signal_state)

    def perceive(self, traci: Any) -> FactoredState:
        """Coleta dados do SUMO via TraCI e gera o vetor de percepção fatorado."""
        if not self.sensor_online:
            # Degradação graciosa por falha de sensor
            return FactoredState(
                intersection_id=self.intersection_id,
                current_phase=self.current_color,
                current_phase_index=self.current_phase_index,
                elapsed_time_in_phase=self.time_in_current_state,
                waiting_times={l: 0.0 for l in self.lanes},
                vehicle_counts={l: 0 for l in self.lanes},
                emergency_present=False,
                sensor_healthy=False,
            )

        waiting_times: Dict[str, float] = {}
        vehicle_counts: Dict[str, int] = {}
        emergency_present = False
        emergency_lane = None

        for lane_id in self.lanes:
            veh_ids = traci.lane.getLastStepVehicleIDs(lane_id)
            vehicle_counts[lane_id] = len(veh_ids)
            total_lane_wait = 0.0

            for v_id in veh_ids:
                speed = traci.vehicle.getSpeed(v_id)
                wait = traci.vehicle.getWaitingTime(v_id)
                if speed < 1.0:
                    total_lane_wait += wait

                v_class = traci.vehicle.getVehicleClass(v_id)
                v_type = traci.vehicle.getTypeID(v_id).lower()
                if (v_class == "emergency" or "ambul" in v_id.lower()
                        or "polic" in v_id.lower() or "emerg" in v_type):
                    emergency_present = True
                    emergency_lane = lane_id

            waiting_times[lane_id] = total_lane_wait
            # Inclui pedestres esperando nos acessos às travessias da rede.
            if lane_id not in self._lane_edges:
                self._lane_edges[lane_id] = traci.lane.getEdgeID(lane_id)
            for person_id in traci.edge.getLastStepPersonIDs(self._lane_edges[lane_id]):
                if traci.person.getLaneID(person_id) == lane_id and traci.person.getSpeed(person_id) < 1.0:
                    waiting_times[lane_id] += traci.person.getWaitingTime(person_id)

        return FactoredState(
            intersection_id=self.intersection_id,
            current_phase=self.current_color,
            current_phase_index=self.current_phase_index,
            elapsed_time_in_phase=self.time_in_current_state,
            waiting_times=waiting_times,
            vehicle_counts=vehicle_counts,
            emergency_present=emergency_present,
            emergency_lane_id=emergency_lane,
            sensor_healthy=True,
        )

    def can_switch_phase(self) -> bool:
        """Verifica se já cumpriu o tempo de verde mínimo de 10s."""
        if self.current_color == PhaseColor.GREEN:
            return self.time_in_current_state >= self.min_green_time
        elif self.current_color == PhaseColor.YELLOW:
            return self.time_in_current_state >= self.yellow_time
        return True

    def must_switch_phase(self) -> bool:
        """Verifica se atingiu o tempo máximo de verde de 60s."""
        return (
            self.current_color == PhaseColor.GREEN
            and self.time_in_current_state >= self.max_green_time
        )

    def apply_command(self, target_phase_idx: int, traci: Any) -> None:
        """Recebe ordem da Central. Se for trocar de fase, força o amarelo de 3s antes."""
        if self.in_transition or target_phase_idx == self.current_phase_index:
            return
        if target_phase_idx not in {p.phase_index for p in self.phases}:
            raise ValueError(f"Fase inexistente: {target_phase_idx}")
        if not self.can_switch_phase():
            return

        if self.current_color == PhaseColor.GREEN:
            self.current_color = PhaseColor.YELLOW
            self.time_in_current_state = 0.0
            self.target_phase_index = target_phase_idx
            self.in_transition = True
            # Converte TODOS os verdes atuais em amarelo; não confunde índice
            # de uma fase verde com o índice de sua fase amarela.
            yellow = "".join("y" if c in "gG" else "r" for c in self.current_phase.signal_state)
            traci.trafficlight.setRedYellowGreenState(self.intersection_id, yellow)

    def step(self, delta_time: float, traci: Any) -> None:
        """Avança o relógio físico do semáforo a cada passo do SUMO."""
        self.time_in_current_state += delta_time

        if self.current_color == PhaseColor.YELLOW and self.time_in_current_state >= self.yellow_time:
            self.current_color = PhaseColor.RED
            self.time_in_current_state = 0.0
            traci.trafficlight.setRedYellowGreenState(
                self.intersection_id, "r" * len(self.current_phase.signal_state)
            )
        elif self.current_color == PhaseColor.RED and self.time_in_current_state >= self.all_red_time:
            self.current_phase_index = self.target_phase_index
            self.target_phase_index = None
            self.current_color = PhaseColor.GREEN
            self.time_in_current_state = 0.0
            self.in_transition = False
            self.switch_count += 1
            traci.trafficlight.setRedYellowGreenState(self.intersection_id, self.current_phase.signal_state)


# ==============================================================================
# AGENTE 2: AGENTE CENTRAL (Coordenação / Heurística A* Adaptada)
# ==============================================================================

class CentralAgent:
    """
    Agente 2: Central de Tráfego Adaptativa
    - Aplica a função de avaliação heurística A* adaptada:
        f(n) = alpha * g(n) + beta * h(n) - gamma * p(n)
        * g(n): Custo real (tempo de espera acumulado medido pelos sensores);
        * h(n): Custo estimado (sensor virtual via Poisson: lambda * T);
        * p(n): Penalidade de Queue Spillback (ocupação espacial da via destino);
    - Onda Verde para veículos de emergência (green wave em cascata);
    - Degradação Graciosa em caso de falha de sensores.
    """

    def __init__(
        self,
        intersections: Dict[str, TrafficLightAgent],
        alpha: float = 1.0,
        beta: float = 1.2,
        gamma: float = 15.0,
        prediction_horizon_T: float = 15.0,
        spillback_threshold: float = 0.80,
        phase_inertia_bonus: float = 0.0,
    ):
        self.intersections = intersections
        self.alpha = alpha
        self.beta = beta
        self.gamma = gamma
        self.prediction_horizon_T = prediction_horizon_T
        self.spillback_threshold = spillback_threshold
        self.phase_inertia_bonus = phase_inertia_bonus

        self.fixed_time_fallback = {"arterial": 45.0, "cross": 25.0}

    def calculate_g(self, state: FactoredState, phase: PhaseDefinition) -> float:
        """g(n) - Custo Real: Tempo de espera acumulado em segundos."""
        if not state.sensor_healthy:
            return 0.0
        return sum(state.waiting_times.get(l, 0.0) for l in phase.active_lanes)

    def calculate_h(self, agent: TrafficLightAgent, state: FactoredState,
                    phase: PhaseDefinition) -> float:
        """h(n) - Sensor Virtual de Poisson: Chegadas estimadas (lambda * T)."""
        arrivals = 0.0
        for l_id in phase.active_lanes:
            lane = agent.lanes.get(l_id)
            if lane:
                arrivals += lane.arrival_rate_lambda * self.prediction_horizon_T
                if state.sensor_healthy and not state.vehicle_counts.get(l_id, 0):
                    arrivals -= lane.arrival_rate_lambda * self.prediction_horizon_T * 0.9
        return arrivals

    def calculate_p(self, agent: TrafficLightAgent, phase: PhaseDefinition, traci: Any) -> float:
        """p(n) - Penalidade de Spillback pela Ocupação Espacial da via destino."""
        max_penalty = 0.0
        for l_id in phase.active_lanes:
            lane = agent.lanes.get(l_id)
            if not lane:
                continue
            destinations = lane.destination_lane_ids or (
                (lane.destination_lane_id,) if lane.destination_lane_id else ()
            )
            for dest_id in destinations:
                num_vehs = traci.lane.getLastStepVehicleNumber(dest_id)
                dest_len = traci.lane.getLength(dest_id)
                if dest_len > 0:
                    occupancy = min(1.0, (num_vehs * lane.avg_vehicle_length) / dest_len)
                    if occupancy >= self.spillback_threshold:
                        excess = (occupancy - self.spillback_threshold) / (1.0 - self.spillback_threshold + 1e-5)
                        max_penalty = max(max_penalty, 100.0 * (excess ** 2))
        return max_penalty

    def evaluate_f(
        self, agent: TrafficLightAgent, state: FactoredState, phase: PhaseDefinition, traci: Any
    ) -> float:
        """Calcula o índice de criticidade f(n). O maior valor recebe o verde."""
        g_val = self.calculate_g(state, phase)
        h_val = self.calculate_h(agent, state, phase)
        p_val = self.calculate_p(agent, phase, traci)

        if not state.sensor_healthy:
            return self.beta * h_val
        return (self.alpha * g_val) + (self.beta * h_val) - (self.gamma * p_val)

    def decide_phase(self, intersection_id: str, traci: Any) -> int:
        """Decide qual fase deve abrir ou permanecer aberta no cruzamento."""
        agent = self.intersections[intersection_id]
        if agent.in_transition:
            return agent.current_phase_index
        state = agent.perceive(traci)

        # Não prolonga verde vazio quando outra aproximação tem veículos.
        if agent.can_switch_phase() and state.sensor_healthy:
            atual = agent.current_phase
            atual_ocupada = any(state.vehicle_counts.get(l, 0) for l in atual.active_lanes)
            alternativas = [
                p for p in agent.phases if p.phase_index != atual.phase_index
                and any(state.vehicle_counts.get(l, 0) for l in p.active_lanes)
            ]
            if not atual_ocupada and alternativas:
                return max(
                    alternativas,
                    key=lambda p: self.calculate_g(state, p) + self.beta * self.calculate_h(agent, state, p),
                ).phase_index

        # As restrições físicas valem também para veículos de emergência.
        if not agent.can_switch_phase():
            return agent.current_phase_index
        if agent.must_switch_phase():
            return agent.next_phase_index()

        # 1. Prioridade de Emergência (Ambulância / Viatura)
        if state.emergency_present and state.emergency_lane_id:
            for p in agent.phases:
                if state.emergency_lane_id in p.active_lanes:
                    return p.phase_index

        # 3. Degradação Graciosa Total (Fallback para tempo fixo se sensor quebrar)
        if not state.sensor_healthy:
            limit = self.fixed_time_fallback["arterial"] if agent.current_phase.is_main_avenue else self.fixed_time_fallback["cross"]
            if state.elapsed_time_in_phase >= limit:
                outras = [p for p in agent.phases if p.phase_index != agent.current_phase_index]
                if outras:
                    return max(
                        outras,
                        key=lambda p: self.evaluate_f(agent, state, p, traci),
                    ).phase_index
                return agent.current_phase_index
            return agent.current_phase_index

        # 4. Decisão Heurística f(n)
        best_idx = agent.current_phase_index
        highest_f = -float("inf")

        for p in agent.phases:
            f_val = self.evaluate_f(agent, state, p, traci)
            if p.phase_index == agent.current_phase_index:
                f_val += self.phase_inertia_bonus

            if f_val > highest_f:
                highest_f = f_val
                best_idx = p.phase_index

        return best_idx

    def step(self, delta_time: float, traci: Any) -> None:
        """Ciclo coordenado executado a cada passo do SUMO."""
        for intersection_id, agent in self.intersections.items():
            agent.step(delta_time, traci)
            target_phase = self.decide_phase(intersection_id, traci)
            agent.apply_command(target_phase, traci)
