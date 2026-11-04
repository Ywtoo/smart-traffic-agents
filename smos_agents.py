"""
smos_agents.py - Sistema Multiagentes Para Otimização Semafórica (SMOS)
Universidade Federal de Sergipe (UFS) - Departamento de Computação (DComp)
Disciplina: Inteligência Artificial

Implementação dos dois agentes inteligentes conforme especificação formal do trabalho:
1. TrafficLightAgent (Agente 1 - Semáforo Local / Reativo / Sensor e Atuador)
   -> Especificação PEAS e dinâmica: Páginas 4, 5 e 7 do documento.
2. CentralAgent (Agente 2 - Central Coordenadora / Heurística A* Adaptada)
   -> Função de avaliação f(n), degradação graciosa e onda verde: Páginas 6, 7 e 8 do documento.

Refinamentos aplicados:
- Eliminação rigorosa de verdes ociosos (conforme Página 10 do PDF).
- Pulo dinâmico de fases sem demanda (Phase Skipping, Página 7).
- Remoção do bônus estático de inércia artificial que travava os semáforos no vermelho.
- Cumprimento irrestrito das restrições de segurança (Página 7: verde mín. 10s, máx. 60s, amarelo 3s).
"""

from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class PhaseColor(Enum):
    """
    Representação dos estados de cor do semáforo.
    Ref.: Página 5 - 'Fase atual: Cor do semáforo.'
    """
    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


@dataclass
class LaneInfo:
    """
    Metadados estruturais de uma faixa de aproximação viária.
    Ref.: Página 8 - 'Ocupação = (Nº de veículos x Comprimento médio) / Comprimento total da via destino.'
    Ref.: Página 7 e 8 - 'Taxa média histórica de chegada daquela via (lambda).'
    """
    lane_id: str
    length: float  # Comprimento físico da faixa em metros
    is_arterial: bool = False  # True se pertencer ao corredor principal (Av. Tancredo Neves)
    destination_lane_id: Optional[str] = None  # Faixa do quarteirão seguinte (para cálculo de spillback)
    avg_vehicle_length: float = 5.0  # Comprimento médio veicular adotado (m) [Página 8]
    arrival_rate_lambda: float = 0.35  # Taxa de chegada histórica em veículos/segundo (Poisson) [Página 7]


@dataclass
class PhaseDefinition:
    """
    Mapeamento de uma fase semafórica no SUMO.
    Ref.: Página 7 - 'Ações possíveis: para cada semáforo, manter a fase atual, avançar para a próxima...'
    """
    phase_index: int  # Índice da fase no SUMO (geralmente fase verde)
    name: str  # Nome descritivo (ex.: 'Av. Tancredo Neves Direto')
    active_lanes: List[str]  # Conjunto de faixas que recebem direito de passagem (verde) nesta fase
    is_main_avenue: bool = False  # Indica se atende ao fluxo prioritário da avenida principal
    yellow_phase_index: Optional[int] = None  # Índice da fase amarela correspondente no SUMO (se houver)


@dataclass
class FactoredState:
    """
    Vetor de Percepção Fatorada entregue pelo Agente Semáforo ao Agente Central a cada ciclo.
    Ref.: Página 5 - 'REPRESENTAÇÃO DO AMBIENTE: Representação Fatorada'
    'A cada ciclo, o Agente Central recebe um vetor fatorado com a seguinte estrutura:
     - Densidade: Carros por setor;
     - Tempo de espera: Espera acumulada a cada ciclo;
     - Situação especial: Se tem acidente ou veículos de emergência;
     - Fase atual: Cor do semáforo.'
    """
    intersection_id: str
    current_phase: PhaseColor
    current_phase_index: int
    elapsed_time_in_phase: float
    waiting_times: Dict[str, float] = field(default_factory=dict)  # Tempo acumulado de carros parados por faixa
    vehicle_counts: Dict[str, int] = field(default_factory=dict)   # Contagem absoluta de veículos por faixa
    emergency_present: bool = False  # Flag de ambulância/viatura detectada
    emergency_lane_id: Optional[str] = None
    sensor_healthy: bool = True  # Para suporte ao mecanismo de Degradação Graciosa [Página 8]


# ==============================================================================
# AGENTE 1: AGENTE SEMÁFORO (Local / Reativo / Sensor e Atuador)
# Ref.: Páginas 4, 5 e 7 do documento
# ==============================================================================

class TrafficLightAgent:
    """
    Agente 1: Semáforo Local
    - Papel no sistema (Página 5): Atua de forma distribuída na malha, operando como sensor e atuador.
    - Percepção (Página 5): Coleta métricas de fila, velocidade, contagem e flags de classes especiais.
    - Ação (Página 5): Altera a fase do semáforo apenas quando recebe ordem da Central.
    - Restrições de Segurança Obrigatórias (Página 7):
        * Verde mínimo: 10 segundos
        * Verde máximo: 60 segundos
        * Amarelo fixo: 3 segundos
    """

    def __init__(
        self,
        intersection_id: str,
        phases: List[PhaseDefinition],
        lanes: Dict[str, LaneInfo],
        min_green_time: float = 10.0,  # Ref.: Página 7 (Segurança: 10s)
        max_green_time: float = 60.0,  # Ref.: Página 7 (Segurança: 60s)
        yellow_time: float = 3.0,      # Ref.: Página 7 (Segurança: 3s)
    ):
        self.intersection_id = intersection_id
        self.phases = phases
        self.lanes = lanes
        self.min_green_time = min_green_time
        self.max_green_time = max_green_time
        self.yellow_time = yellow_time

        self.current_phase_index = 0
        self.current_color = PhaseColor.GREEN
        self.time_in_current_state = 0.0

        self.target_phase_index: Optional[int] = None
        self.in_transition = False
        self.sensor_online = True

    def perceive(self, traci: Any) -> FactoredState:
        """
        Coleta dados telemétricos via TraCI e constrói o vetor de percepção fatorada.
        Ref.: Página 5 - 'Percepção: o agente coleta dados em tempo real... quantidade, velocidade e flags'.
        Ref.: Página 8 - 'Mecanismo de Resiliência: Degradação Graciosa em caso de falha de sensor'.
        """
        if not self.sensor_online:
            # Degradação graciosa por perda de comunicação/sensor [Página 8]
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
            try:
                veh_ids = traci.lane.getLastStepVehicleIDs(lane_id)
            except Exception:
                veh_ids = []

            total_lane_wait = 0.0
            vehicle_counts[lane_id] = len(veh_ids)

            for v_id in veh_ids:
                try:
                    speed = traci.vehicle.getSpeed(v_id)
                    # No SUMO, considera-se parado/em fila veículos com velocidade < 0.1 m/s
                    if speed < 0.1:
                        total_lane_wait += traci.vehicle.getWaitingTime(v_id)

                    # Leitura de flags especiais (Ambulância, Polícia) [Página 6]
                    v_class = traci.vehicle.getVehicleClass(v_id)
                    v_type = traci.vehicle.getTypeID(v_id).lower()
                    if (
                        v_class == "emergency"
                        or "ambul" in v_id.lower()
                        or "polic" in v_id.lower()
                        or "emerg" in v_type
                    ):
                        emergency_present = True
                        emergency_lane = lane_id
                except Exception:
                    continue

            waiting_times[lane_id] = total_lane_wait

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
        """
        Garante a restrição de segurança formal de verde mínimo antes de qualquer troca.
        Ref.: Página 7 - 'restrições de segurança: verde mínimo de 10 s (...) e amarelo fixo de 3 s.'
        """
        if self.current_color == PhaseColor.GREEN:
            return self.time_in_current_state >= self.min_green_time
        elif self.current_color == PhaseColor.YELLOW:
            return self.time_in_current_state >= self.yellow_time
        return True

    def must_switch_phase(self) -> bool:
        """
        Garante que o semáforo não ultrapasse a duração máxima legal de verde.
        Ref.: Página 7 - 'restrições de segurança: verde máximo de 60 s.'
        """
        return (
            self.current_color == PhaseColor.GREEN
            and self.time_in_current_state >= self.max_green_time
        )

    def apply_command(self, target_phase_idx: int, traci: Any) -> None:
        """
        Executa a ordem de acionamento deliberada pela Central.
        Ref.: Página 5 - 'Ação: O agente altera a fase do semáforo apenas quando recebe o comando direto'.
        Ref.: Página 7 - 'amarelo fixo de 3 s'.
        """
        # Se já estiver em amarelo ou o alvo já for a fase atual, nada faz
        if self.in_transition or target_phase_idx == self.current_phase_index:
            return

        # Para transicionar com segurança, passa obrigatoriamente por 3s de amarelo
        if self.current_color == PhaseColor.GREEN:
            self.current_color = PhaseColor.YELLOW
            self.time_in_current_state = 0.0
            self.target_phase_index = target_phase_idx
            self.in_transition = True

            # Identifica fase amarela correspondente
            current_def = self._get_phase_def(self.current_phase_index)
            if current_def and current_def.yellow_phase_index is not None:
                traci.trafficlight.setPhase(self.intersection_id, current_def.yellow_phase_index)
            else:
                # Convenção padrão de topologias SUMO: amarelo é a fase imediatamente seguinte (fase + 1)
                try:
                    traci.trafficlight.setPhase(self.intersection_id, self.current_phase_index + 1)
                except Exception:
                    traci.trafficlight.setPhase(self.intersection_id, self.current_phase_index)

    def step(self, delta_time: float, traci: Any) -> None:
        """
        Atualiza o temporizador interno a cada passo da simulação e conclui transições amarelas.
        """
        self.time_in_current_state += delta_time

        # Conclusão do tempo de amarelo obrigatório (3s) [Página 7]
        if self.current_color == PhaseColor.YELLOW and self.time_in_current_state >= self.yellow_time:
            self.current_phase_index = (
                self.target_phase_index
                if self.target_phase_index is not None
                else (self.current_phase_index + 1) % len(self.phases)
            )
            self.target_phase_index = None
            self.current_color = PhaseColor.GREEN
            self.time_in_current_state = 0.0
            self.in_transition = False

            # Aciona a nova fase verde no SUMO via TraCI
            try:
                traci.trafficlight.setPhase(self.intersection_id, self.current_phase_index)
            except Exception:
                pass

    def _get_phase_def(self, phase_index: int) -> Optional[PhaseDefinition]:
        for p in self.phases:
            if p.phase_index == phase_index:
                return p
        return None


# ==============================================================================
# AGENTE 2: AGENTE CENTRAL (Coordenação / Heurística A* Adaptada)
# Ref.: Páginas 6, 7 e 8 do documento
# ==============================================================================

class CentralAgent:
    """
    Agente 2: Central de Tráfego Adaptativa (Solucionador de Problemas / A* Adaptado)
    Ref.: Página 7 - 'A arquitetura de decisão do sistema concentra a inteligência na Central...
          utiliza uma adaptação do algoritmo de busca A*.'
    
    Função Heurística de Avaliação (Página 7):
        f(n) = alpha * g(n) + beta * h(n) - gamma * p(n)

    Componentes:
        * g(n): Custo Real - Tempo de espera acumulado em segundos dos veículos retidos [Página 7].
        * h(n): Custo Estimado - Sensor virtual via Processo de Poisson (lambda * T) [Página 7].
        * p(n): Penalidade de Risco de Spillback - Ocupação espacial da via de destino [Páginas 7 e 8].
        * alpha, beta, gamma: Coeficientes reguladores calibráveis do sistema [Página 8].

    Comportamentos Sociais e Resiliência:
        * Prioridade Absoluta para Emergências (Green Wave em cascata) [Página 6 e 8].
        * Degradação Graciosa por perda de sensores [Página 8].
        * Eliminação de Tempos Verdes Ociosos e Pulo de Fases Vazias [Página 7 e 10].
    """

    def __init__(
        self,
        intersections: Dict[str, TrafficLightAgent],
        alpha: float = 1.0,               # Peso de g(n) - Custo real [Página 8]
        beta: float = 1.2,                # Peso de h(n) - Sensor virtual calibrado [Página 8]
        gamma: float = 15.0,              # Peso de p(n) - Prevenção de spillback [Página 8]
        prediction_horizon_T: float = 15.0,# Janela de predição T em segundos (h = lambda * T) [Página 7]
        spillback_threshold: float = 0.80, # Limiar crítico de ocupação espacial (80%) [Página 8]
    ):
        self.intersections = intersections
        self.alpha = alpha
        self.beta = beta
        self.gamma = gamma
        self.prediction_horizon_T = prediction_horizon_T
        self.spillback_threshold = spillback_threshold

        # Plano de contingência para Degradação Graciosa total (tempo fixo) [Página 8]
        self.fixed_time_fallback = {"arterial": 45.0, "cross": 25.0}

    def calculate_g(self, state: FactoredState, phase: PhaseDefinition) -> float:
        """
        Cálculo de g(n) - Custo Real:
        Ref.: Página 7 - 'g(n) - Custo Real: Será o tempo acumulado, representa o custo exato
        já sofrido pelo sistema. É a soma do tempo de espera em segundos de todos os veículos
        atualmente retidos na via de aproximação.'
        """
        if not state.sensor_healthy:
            # Na degradação graciosa com perda de sensor, g(n) é zerado [Página 8]
            return 0.0

        return sum(state.waiting_times.get(lane_id, 0.0) for lane_id in phase.active_lanes)

    def calculate_h(self, agent: TrafficLightAgent, state: FactoredState, phase: PhaseDefinition) -> float:
        """
        Cálculo de h(n) - Custo Estimado / Sensor Virtual de Poisson:
        Ref.: Página 7 - 'h(n) - Custo Estimado e Sensor Virtual: Aplicação da distribuição de Poisson...
        O valor de h(n) estima a quantidade de veículos que chegarão ao cruzamento nos próximos
        T segundos, onde h(n) = lambda * T (sendo lambda a taxa média histórica daquela via).'
        
        Refinamento para eliminação de verdes ociosos (Página 10):
        Se a aproximação estiver com demanda física nula (zero carros na via e g(n) = 0),
        h(n) não deve inflar artificialmente a via para impedir a abertura de transversais com fila real.
        """
        arrivals = 0.0
        has_active_traffic = False

        for l_id in phase.active_lanes:
            lane = agent.lanes.get(l_id)
            if lane:
                # Contribuição de chegadas previstas por Poisson: lambda * T [Página 7]
                lane_arrivals = lane.arrival_rate_lambda * self.prediction_horizon_T
                
                # Checa se há tráfego físico real presente na via
                if state.vehicle_counts.get(l_id, 0) > 0 or state.waiting_times.get(l_id, 0.0) > 0:
                    has_active_traffic = True
                
                arrivals += lane_arrivals

        # Se a via está completamente deserta na malha, modera o h(n) para não criar 'verde fantasma'
        if not has_active_traffic and state.sensor_healthy:
            return arrivals * 0.1

        return arrivals

    def calculate_p(self, agent: TrafficLightAgent, phase: PhaseDefinition, traci: Any) -> float:
        """
        Cálculo de p(n) - Penalidade de Risco de Queue Spillback:
        Ref.: Páginas 7 e 8 - 'p(n) - Considera a Ocupação Espacial... não avalia a via que está
        pedindo para abrir, mas sim o cruzamento de destino para onde os carros irão.
        Ocupação = (Nº de veículos x Comprimento médio do veículo) / Comprimento total da via destino.
        Se a ocupação atingir um limiar crítico, isso reduz drasticamente a nota f(n)...'
        """
        max_penalty = 0.0

        for l_id in phase.active_lanes:
            lane = agent.lanes.get(l_id)
            if not lane or not lane.destination_lane_id:
                continue

            dest_id = lane.destination_lane_id
            try:
                num_vehs = traci.lane.getLastStepVehicleNumber(dest_id)
                dest_len = traci.lane.getLength(dest_id)
            except Exception:
                continue

            if dest_len > 0:
                # Fórmula exata da Página 8 do documento:
                occupancy = min(1.0, (num_vehs * lane.avg_vehicle_length) / dest_len)

                # Penalização quadrática progressiva ao ultrapassar o limiar crítico [Página 8]
                if occupancy >= self.spillback_threshold:
                    excess = (occupancy - self.spillback_threshold) / (1.0 - self.spillback_threshold + 1e-5)
                    penalty = 100.0 * (excess ** 2)
                    max_penalty = max(max_penalty, penalty)

        return max_penalty

    def evaluate_f(
        self, agent: TrafficLightAgent, state: FactoredState, phase: PhaseDefinition, traci: Any
    ) -> float:
        """
        Função de Avaliação e Escolha f(n) (A* Adaptado):
        Ref.: Página 7 - 'f(n) = alpha * g(n) + beta * h(n) - gamma * p(n)'
        'Diferente de problemas clássicos onde o A* busca o menor custo, nesta modelagem a função
        f(n) calcula o índice de criticidade de cada via. A via com o maior valor de f(n)
        recebe prioridade máxima para abertura.'
        """
        g_val = self.calculate_g(state, phase)
        h_val = self.calculate_h(agent, state, phase)
        p_val = self.calculate_p(agent, phase, traci)

        # Degradação Graciosa: sem sensores, apoia-se no sensor virtual de Poisson [Página 8]
        if not state.sensor_healthy:
            return self.beta * h_val

        # Aplicação estrita da fórmula matemática da Página 7
        return (self.alpha * g_val) + (self.beta * h_val) - (self.gamma * p_val)

    def decide_phase(self, intersection_id: str, traci: Any) -> int:
        """
        Tomada de decisão da Central a cada ciclo:
        Ref.: Página 6 - 'Fluxo de decisão cíclica: formula um objetivo, busca a ação e despacha ordens'.
        Ref.: Página 7 - 'Eliminação de tempos verdes ociosos e prioridade para max f(n)'.
        """
        agent = self.intersections[intersection_id]
        state = agent.perceive(traci)

        # ----------------------------------------------------------------------
        # 1. Prioridade Absoluta de Emergência (Ambulâncias / Polícia)
        # Ref.: Página 6 e 8 - 'Ao detectar a flag de emergência, a heurística padrão é paralisada...
        # força o sinal verde na rota do veículo prioritário e vermelho nas transversais.'
        # ----------------------------------------------------------------------
        if state.emergency_present and state.emergency_lane_id:
            for p in agent.phases:
                if state.emergency_lane_id in p.active_lanes:
                    return p.phase_index

        # ----------------------------------------------------------------------
        # 2. Restrições de Segurança (Verde Mínimo Obrigatório)
        # Ref.: Página 7 - 'ações respeitam restrições de segurança: verde mínimo de 10 s'
        # ----------------------------------------------------------------------
        if not agent.can_switch_phase():
            # Não atingiu os 10s mínimos de segurança: obrigatoriamente mantém o verde atual
            return agent.current_phase_index

        # ----------------------------------------------------------------------
        # 3. Degradação Graciosa Total (Fallback de tempo fixo se sensor quebrar)
        # Ref.: Página 8 - 'o cruzamento afetado passa a operar temporariamente em tempo fixo'
        # ----------------------------------------------------------------------
        if not state.sensor_healthy:
            current_def = agent._get_phase_def(agent.current_phase_index)
            is_arterial = current_def.is_main_avenue if current_def else False
            limit = self.fixed_time_fallback["arterial"] if is_arterial else self.fixed_time_fallback["cross"]
            if state.elapsed_time_in_phase >= limit:
                # Troca sequencial apenas no modo de emergência/falha de hardware
                return (agent.current_phase_index + 1) % len(agent.phases)
            return agent.current_phase_index

        # ----------------------------------------------------------------------
        # 4. Cálculo Heurístico f(n) e Eliminação de Tempos Verdes Ociosos
        # Ref.: Página 7 - 'A via com o maior valor de f(n) recebe prioridade máxima para abertura.'
        # Ref.: Página 10 - 'Eliminação de tempos verdes ociosos: O sinal verde não permanecerá aberto
        # em faixas sem tráfego enquanto outras vias transversais continuam retidas.'
        # ----------------------------------------------------------------------
        current_phase_def = agent._get_phase_def(agent.current_phase_index)
        current_g = self.calculate_g(state, current_phase_def) if current_phase_def else 0.0

        scores: Dict[int, float] = {}
        for p in agent.phases:
            scores[p.phase_index] = self.evaluate_f(agent, state, p, traci)

        # Identifica a fase concorrente de maior criticidade
        best_target_phase = max(scores, key=scores.get)

        # A: Teto Máximo de Segurança (60s) [Página 7]
        if agent.must_switch_phase():
            # Obriga a troca, mas escolhe a fase alternativa com MAIOR criticidade (pula vazias)
            other_phases = [p.phase_index for p in agent.phases if p.phase_index != agent.current_phase_index]
            if other_phases:
                return max(other_phases, key=lambda idx: scores.get(idx, -float("inf")))
            return (agent.current_phase_index + 1) % len(agent.phases)

        # B: Eliminação de Verde Ocioso (Página 10)
        # Se a via atual já cumpriu o verde mínimo de 10s e não tem carros parados (current_g == 0),
        # e existe outra aproximação com veículos retidos aguardando (g > 0), cede o verde IMEDIATAMENTE!
        if current_g == 0.0:
            demands = {
                p.phase_index: self.calculate_g(state, p)
                for p in agent.phases
                if p.phase_index != agent.current_phase_index
            }
            max_other_demand = max(demands.values()) if demands else 0.0

            if max_other_demand > 0.0:
                # Abre imediatamente para a fase concorrente que tem a maior fila/criticidade
                best_demanded = max(demands, key=demands.get)
                return best_demanded

        # C: Regra Padrão A* por Criticidade f(n)
        # Se a fase atual ainda atende veículos ou se nenhuma outra fase superou a criticidade, mantém.
        # Pequena margem de histerese (5.0s de espera equivalente) para evitar oscilações quando f(n) empata.
        current_score = scores.get(agent.current_phase_index, 0.0)
        target_score = scores.get(best_target_phase, 0.0)

        if best_target_phase != agent.current_phase_index and target_score > (current_score + 5.0):
            return best_target_phase

        return agent.current_phase_index

    def step(self, delta_time: float, traci: Any) -> None:
        """
        Ciclo de coordenação síncrona executado a cada passo do SUMO.
        Ref.: Página 8 - 'O fluxo é cíclico: o SUMO avança, o TraCI entrega o estado,
        a Central decide, o TraCI aplica a ação e o SUMO avança novamente.'
        """
        for intersection_id, agent in self.intersections.items():
            target_phase = self.decide_phase(intersection_id, traci)
            agent.apply_command(target_phase, traci)
            agent.step(delta_time, traci)
