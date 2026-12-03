"""
smos_agentes.py - Sistema Multiagentes Para Otimização Semafórica (SMOS)
Universidade Federal de Sergipe (UFS) - Departamento de Computação (DComp)
Disciplina: Inteligência Artificial

Implementação dos dois agentes inteligentes conforme especificação formal do trabalho:
1. TrafficLightAgent (Agente 1 - Semáforo Local / Reativo / Sensor e Atuador)
   -> Especificação PEAS e dinâmica: Páginas 4, 5 e 7 do documento.
2. CentralAgent (Agente 2 - Central Coordenadora / Heurística A* Adaptada)
   -> Função de avaliação f(n), degradação graciosa e onda verde: Páginas 6, 7 e 8 do documento.

Refinamentos técnicos e correções aplicadas:
- Sincronia estrita com o temporizador interno do SUMO via setPhaseDuration (evita troca prematura nativa).
- Ordem correta de atualização temporal no ciclo (step antes de decide_phase/apply_command),
  garantindo rigorosamente verde mínimo = 10s, verde máximo = 60s e amarelo fixo = 3s.
- Proteção contra corte prematuro de pelotão durante escoamento ativo (sem sacrificar eliminação de verde ocioso).
- Equilíbrio dimensional na função f(n) = alpha * g(n) + beta * h(n) - gamma * p(n),
  convertendo chegadas estimadas de Poisson (lambda * T) para espera projetada equivalente no horizonte T.
- Limpeza de via em cascata (Green Wave) para emergências consultando traci.vehicle.getNextTLS().
- Degradação Graciosa explícita em dois níveis (probabilístico via Poisson e tempo fixo de contingência).
- Exposição completa de hiperparâmetros com exportação via get_config() / to_dict().
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class PhaseColor(Enum):
    """
    Representação dos estados de cor do semáforo.
    Ref.: Página 5 - 'Fase atual: Cor do semáforo.'
    """

    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


class DegradationMode(Enum):
    """
    Níveis de Degradação Graciosa em caso de falha de sensores/comunicação.
    Ref.: Páginas 6 e 8 - 'Mecanismo de Resiliência: Degradação Graciosa'.
      - PROBABILISTIC: perda parcial/sensor indisponível; usa histórico de Poisson h(n) como sensor virtual.
      - FIXED_TIME: inobservabilidade total; rebaixa o cruzamento para plano determinístico de tempo fixo.
    """

    PROBABILISTIC = "probabilistic"
    FIXED_TIME = "fixed_time"


def eh_veiculo_emergencia(
    vehicle_id: str,
    vehicle_type: str = "",
    vehicle_class: str = "",
) -> bool:
    """
    Critério unificado para identificação de veículos prioritários (ambulâncias,
    viaturas policiais e classes de emergência) compartilhado entre os agentes
    e o script de benchmark.
    """
    v_id_low = (vehicle_id or "").lower()
    v_type_low = (vehicle_type or "").lower()
    v_class_low = (vehicle_class or "").lower()

    if v_class_low == "emergency":
        return True

    palavras_chave = ("emerg", "ambul", "polic")
    return any(chave in v_id_low or chave in v_type_low for chave in palavras_chave)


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
    active_link_indices: List[int] = field(default_factory=list)  # Índices de link no SUMO (para Green Wave)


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
    vehicle_counts: Dict[str, int] = field(default_factory=dict)  # Contagem absoluta de veículos por faixa
    halting_counts: Dict[str, int] = field(default_factory=dict)  # Quantidade de veículos parados (fila)
    moving_counts: Dict[str, int] = field(default_factory=dict)  # Veículos em escoamento ativo (v >= 0.1 m/s)
    mean_speeds: Dict[str, float] = field(default_factory=dict)  # Velocidade média por faixa (m/s)
    emergency_present: bool = False  # Flag de ambulância/viatura detectada localmente
    emergency_lane_id: Optional[str] = None
    sensor_healthy: bool = True  # Para suporte ao mecanismo de Degradação Graciosa [Página 8]
    degradation_mode: DegradationMode = DegradationMode.PROBABILISTIC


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
        yellow_time: float = 3.0,  # Ref.: Página 7 (Segurança: 3s)
        green_phase_lock_duration: float = 9999.0,  # Trava o temporizador nativo do SUMO
        degradation_mode: DegradationMode | str = DegradationMode.PROBABILISTIC,
    ):
        self.intersection_id = intersection_id
        self.phases = phases
        self.lanes = lanes
        self.min_green_time = float(min_green_time)
        self.max_green_time = float(max_green_time)
        self.yellow_time = float(yellow_time)
        self.green_phase_lock_duration = float(max(green_phase_lock_duration, self.max_green_time + 10.0))
        self.degradation_mode = (
            degradation_mode
            if isinstance(degradation_mode, DegradationMode)
            else DegradationMode(str(degradation_mode).lower())
        )

        # Inicializa sempre com o primeiro índice de fase verde válido definido na lista
        self.current_phase_index = phases[0].phase_index if phases else 0
        self.current_color = PhaseColor.GREEN
        self.time_in_current_state = 0.0

        self.target_phase_index: Optional[int] = None
        self.in_transition = False
        self.sensor_online = True
        self._sumo_initialized = False

        # Cache de comprimento das faixas de destino para evitar chamadas repetidas no TraCI
        self._cache_comprimento_destino: Dict[str, float] = {}

    def set_sensor_status(
        self,
        online: bool,
        degradation_mode: Optional[DegradationMode | str] = None,
    ) -> None:
        """
        Permite simular falhas e recuperações de sensor/comunicação em tempo de execução,
        selecionando o nível de Degradação Graciosa desejado.
        """
        self.sensor_online = bool(online)
        if degradation_mode is not None:
            self.degradation_mode = (
                degradation_mode
                if isinstance(degradation_mode, DegradationMode)
                else DegradationMode(str(degradation_mode).lower())
            )

    def get_config(self) -> Dict[str, Any]:
        """Exporta os hiperparâmetros configuráveis do agente local."""
        return {
            "intersection_id": self.intersection_id,
            "min_green_time": self.min_green_time,
            "max_green_time": self.max_green_time,
            "yellow_time": self.yellow_time,
            "green_phase_lock_duration": self.green_phase_lock_duration,
            "degradation_mode": self.degradation_mode.value,
            "num_phases": len(self.phases),
            "num_lanes": len(self.lanes),
        }

    def to_dict(self) -> Dict[str, Any]:
        """Alias de exportação da configuração do agente local."""
        return self.get_config()

    def _lock_green_phase_in_sumo(self, traci: Any, force_set_phase: bool = False) -> None:
        """
        Garante que apenas o agente controle as trocas de fase no SUMO, travando
        a duração da fase verde atual com valor alto via setPhaseDuration.
        """
        try:
            if force_set_phase:
                traci.trafficlight.setPhase(self.intersection_id, self.current_phase_index)
            traci.trafficlight.setPhaseDuration(self.intersection_id, self.green_phase_lock_duration)
        except Exception:
            pass

    def initialize_sumo_control(self, traci: Any) -> None:
        """
        Assume explicitamente o controle da interseção no SUMO na inicialização,
        definindo a fase verde inicial e travando o temporizador nativo do .net.xml.
        """
        self._lock_green_phase_in_sumo(traci, force_set_phase=True)
        self._sumo_initialized = True

    def get_next_sequential_phase_index(self) -> int:
        """
        Retorna o próximo phase_index válido dentro da lista de fases verdes configuradas.
        Corrige o bug onde (current_phase_index + 1) % len(phases) caía em fases amarelas do SUMO.
        """
        if not self.phases:
            return 0
        for idx_lista, definicao_fase in enumerate(self.phases):
            if definicao_fase.phase_index == self.current_phase_index:
                proximo_idx_lista = (idx_lista + 1) % len(self.phases)
                return self.phases[proximo_idx_lista].phase_index
        return self.phases[0].phase_index

    def find_phase_for_link_index(self, link_index: int) -> Optional[int]:
        """Retorna a fase verde que atende o link_index informado (usado no Green Wave)."""
        for p in self.phases:
            if link_index in p.active_link_indices:
                return p.phase_index
        return None

    def find_phase_for_lane(self, lane_id: str) -> Optional[int]:
        """Retorna a fase verde que libera a faixa informada."""
        for p in self.phases:
            if lane_id in p.active_lanes:
                return p.phase_index
        return None

    def perceive(self, traci: Any, ids_emergencia_ativos: set[str]) -> FactoredState:
        """
        Coleta dados telemétricos via TraCI de forma otimizada e constrói o vetor fatorado.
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
                halting_counts={l: 0 for l in self.lanes},
                moving_counts={l: 0 for l in self.lanes},
                mean_speeds={l: 0.0 for l in self.lanes},
                emergency_present=False,
                sensor_healthy=False,
                degradation_mode=self.degradation_mode,
            )

        waiting_times: Dict[str, float] = {}
        vehicle_counts: Dict[str, int] = {}
        halting_counts: Dict[str, int] = {}
        moving_counts: Dict[str, int] = {}
        mean_speeds: Dict[str, float] = {}
        emergency_present = False
        emergency_lane = None

        for lane_id in self.lanes:
            try:
                # OTIMIZAÇÃO TRACI: Leitura agregada direta do C++ sem iterar veículo por veículo
                tempo_espera_faixa = traci.lane.getWaitingTime(lane_id)
                qtd_veiculos_faixa = traci.lane.getLastStepVehicleNumber(lane_id)
                qtd_parados_faixa = traci.lane.getLastStepHaltingNumber(lane_id)
                vel_media_faixa = (
                    traci.lane.getLastStepMeanSpeed(lane_id) if qtd_veiculos_faixa > 0 else 0.0
                )

                waiting_times[lane_id] = float(tempo_espera_faixa)
                vehicle_counts[lane_id] = int(qtd_veiculos_faixa)
                halting_counts[lane_id] = int(qtd_parados_faixa)
                moving_counts[lane_id] = max(0, int(qtd_veiculos_faixa) - int(qtd_parados_faixa))
                mean_speeds[lane_id] = float(vel_media_faixa)

                # Só consulta IDs de veículos na faixa se houver alguma emergência ativa na malha inteira
                if ids_emergencia_ativos and qtd_veiculos_faixa > 0 and not emergency_present:
                    ids_na_faixa = traci.lane.getLastStepVehicleIDs(lane_id)
                    for v_id in ids_na_faixa:
                        if v_id in ids_emergencia_ativos:
                            emergency_present = True
                            emergency_lane = lane_id
                            break
            except Exception:
                waiting_times[lane_id] = 0.0
                vehicle_counts[lane_id] = 0
                halting_counts[lane_id] = 0
                moving_counts[lane_id] = 0
                mean_speeds[lane_id] = 0.0

        return FactoredState(
            intersection_id=self.intersection_id,
            current_phase=self.current_color,
            current_phase_index=self.current_phase_index,
            elapsed_time_in_phase=self.time_in_current_state,
            waiting_times=waiting_times,
            vehicle_counts=vehicle_counts,
            halting_counts=halting_counts,
            moving_counts=moving_counts,
            mean_speeds=mean_speeds,
            emergency_present=emergency_present,
            emergency_lane_id=emergency_lane,
            sensor_healthy=True,
            degradation_mode=self.degradation_mode,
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
        if not self._sumo_initialized:
            self.initialize_sumo_control(traci)

        # Se já estiver em amarelo, aguarda conclusão segura do tempo de amarelo
        if self.in_transition:
            return

        # Se a ordem é manter a fase verde atual, renova o travamento da duração no SUMO
        if target_phase_idx == self.current_phase_index:
            if self.current_color == PhaseColor.GREEN:
                self._lock_green_phase_in_sumo(traci, force_set_phase=False)
            return

        # Para transicionar com segurança, passa obrigatoriamente por 3s de amarelo
        if self.current_color == PhaseColor.GREEN:
            self.current_color = PhaseColor.YELLOW
            self.time_in_current_state = 0.0
            self.target_phase_index = target_phase_idx
            self.in_transition = True

            # Identifica fase amarela correspondente e define duração compatível com yellow_time
            current_def = self._get_phase_def(self.current_phase_index)
            if current_def and current_def.yellow_phase_index is not None:
                yellow_idx = current_def.yellow_phase_index
            else:
                # Convenção padrão de topologias SUMO: amarelo é a fase imediatamente seguinte (fase + 1)
                yellow_idx = self.current_phase_index + 1

            try:
                traci.trafficlight.setPhase(self.intersection_id, yellow_idx)
                traci.trafficlight.setPhaseDuration(self.intersection_id, self.yellow_time)
            except Exception:
                try:
                    traci.trafficlight.setPhase(self.intersection_id, self.current_phase_index)
                    traci.trafficlight.setPhaseDuration(self.intersection_id, self.yellow_time)
                except Exception:
                    pass

    def step(self, delta_time: float, traci: Any) -> None:
        """
        Atualiza o temporizador interno com o tempo efetivamente decorrido desde o último passo
        da simulação e conclui transições amarelas exatamente ao atingir self.yellow_time.
        """
        if not self._sumo_initialized:
            self.initialize_sumo_control(traci)

        self.time_in_current_state += float(delta_time)

        # Conclusão do tempo de amarelo obrigatório (3s) [Página 7]
        if self.current_color == PhaseColor.YELLOW and self.time_in_current_state >= self.yellow_time:
            self.current_phase_index = (
                self.target_phase_index
                if self.target_phase_index is not None
                else self.get_next_sequential_phase_index()
            )
            self.target_phase_index = None
            self.current_color = PhaseColor.GREEN
            self.time_in_current_state = 0.0
            self.in_transition = False

            # Aciona a nova fase verde no SUMO e trava a duração para manter controle exclusivo
            self._lock_green_phase_in_sumo(traci, force_set_phase=True)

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

    Coerência dimensional:
        - g(n): espera real acumulada em segundos-veículo (veíc·s).
        - h(n): a partir das chegadas estimadas de Poisson N_est = lambda * T,
          projeta a espera esperada equivalente no horizonte T:
              h(n) = (lambda * T) * (T / 2)   [veíc·s]
          (pois em um processo de Poisson homogêneo sobre [0, T], cada chegada
          aguarda em média T / 2 segundos na janela de predição).
        - p(n): penalidade quadrática de risco de Queue Spillback na via de destino.
    """

    def __init__(
        self,
        intersections: Dict[str, TrafficLightAgent],
        alpha: float = 1.0,  # Peso de g(n) - Custo real [Página 8]
        beta: float = 1.2,  # Peso de h(n) - Sensor virtual calibrado [Página 8]
        gamma: float = 15.0,  # Peso de p(n) - Prevenção de spillback [Página 8]
        prediction_horizon_T: float = 15.0,  # Janela de predição T em segundos (Poisson) [Página 7]
        spillback_threshold: float = 0.80,  # Limiar crítico de ocupação espacial (80%) [Página 8]
        switch_margin: float = 10.0,  # Margem de histerese para troca de fase (veíc·s)
        active_flow_bonus_per_vehicle: float = 8.0,  # Proteção de escoamento de pelotão na fase verde atual (s-eq/veíc)
        max_platoon_vehicles: int = 12,  # Limite superior de veículos contabilizados no bônus de escoamento
        idle_h_damping: float = 0.1,  # Atenuação de h(n) quando a faixa está sem veículos (evita verde fantasma)
        emergency_green_wave_distance: float = 350.0,  # Distância de antecipação em cascata para emergências (m)
        emergency_green_wave_max_intersections: int = 3,  # Máximo de cruzamentos à frente pré-abertos em cascata
        degradation_mode: DegradationMode | str = DegradationMode.PROBABILISTIC,
        fixed_time_arterial: float = 45.0,  # Tempo fixo de contingência na via arterial (s)
        fixed_time_cross: float = 25.0,  # Tempo fixo de contingência na via transversal (s)
    ):
        self.intersections = intersections
        self.alpha = float(alpha)
        self.beta = float(beta)
        self.gamma = float(gamma)
        self.prediction_horizon_T = float(prediction_horizon_T)
        self.spillback_threshold = float(spillback_threshold)
        self.switch_margin = float(switch_margin)
        self.active_flow_bonus_per_vehicle = float(active_flow_bonus_per_vehicle)
        self.max_platoon_vehicles = int(max_platoon_vehicles)
        self.idle_h_damping = float(idle_h_damping)
        self.emergency_green_wave_distance = float(emergency_green_wave_distance)
        self.emergency_green_wave_max_intersections = int(emergency_green_wave_max_intersections)
        self.degradation_mode = (
            degradation_mode
            if isinstance(degradation_mode, DegradationMode)
            else DegradationMode(str(degradation_mode).lower())
        )

        # Plano de contingência para Degradação Graciosa total (tempo fixo) [Página 8]
        self.fixed_time_fallback: Dict[str, float] = {
            "arterial": float(fixed_time_arterial),
            "cross": float(fixed_time_cross),
        }

        # Conjunto rastreado de veículos de emergência ativos na simulação (evita varredura repetitiva)
        self._veiculos_emergencia_ativos: set[str] = set()

        # Mapa de pré-abertura em cascata (Green Wave): intersection_id -> (distancia_m, target_phase_index)
        self._emergencia_green_wave: Dict[str, Tuple[float, int]] = {}

    def initialize(self, traci: Any) -> None:
        """
        Inicializa o controle exclusivo em todos os semáforos gerenciados, travando
        as durações nativas no SUMO logo no início da simulação.
        """
        for agent in self.intersections.values():
            agent.initialize_sumo_control(traci)

    def get_config(self) -> Dict[str, Any]:
        """
        Exporta todos os hiperparâmetros relevantes do controlador SMOS para registro
        automático e reprodutibilidade dos experimentos.
        """
        sample_agent = next(iter(self.intersections.values()), None)
        return {
            "alpha": self.alpha,
            "beta": self.beta,
            "gamma": self.gamma,
            "prediction_horizon_T": self.prediction_horizon_T,
            "spillback_threshold": self.spillback_threshold,
            "switch_margin": self.switch_margin,
            "active_flow_bonus_per_vehicle": self.active_flow_bonus_per_vehicle,
            "max_platoon_vehicles": self.max_platoon_vehicles,
            "idle_h_damping": self.idle_h_damping,
            "emergency_green_wave_distance": self.emergency_green_wave_distance,
            "emergency_green_wave_max_intersections": self.emergency_green_wave_max_intersections,
            "degradation_mode": self.degradation_mode.value,
            "fixed_time_arterial": self.fixed_time_fallback["arterial"],
            "fixed_time_cross": self.fixed_time_fallback["cross"],
            "min_green_time": sample_agent.min_green_time if sample_agent else 10.0,
            "max_green_time": sample_agent.max_green_time if sample_agent else 60.0,
            "yellow_time": sample_agent.yellow_time if sample_agent else 3.0,
            "green_phase_lock_duration": sample_agent.green_phase_lock_duration if sample_agent else 9999.0,
            "num_intersections": len(self.intersections),
        }

    def to_dict(self) -> Dict[str, Any]:
        """Alias de exportação dos hiperparâmetros da Central."""
        return self.get_config()

    def _atualizar_registro_emergencias(self, traci: Any) -> None:
        """
        Atualiza o conjunto de veículos de emergência ativos e calcula o mapa de
        limpeza de via em cascata (Green Wave) usando traci.vehicle.getNextTLS().
        """
        try:
            # Remove veículos que já chegaram ao destino
            chegaram = traci.simulation.getArrivedIDList()
            for v_id in chegaram:
                self._veiculos_emergencia_ativos.discard(v_id)

            # Inspeciona apenas veículos recém-inseridos no passo atual
            partiram = traci.simulation.getDepartedIDList()
            for v_id in partiram:
                v_class = traci.vehicle.getVehicleClass(v_id)
                v_type = traci.vehicle.getTypeID(v_id)
                if eh_veiculo_emergencia(v_id, v_type, v_class):
                    self._veiculos_emergencia_ativos.add(v_id)
        except Exception:
            pass

        # Recalcula a onda verde em cascata a cada passo com base na rota real das emergências ativas
        self._emergencia_green_wave.clear()
        if not self._veiculos_emergencia_ativos:
            return

        veiculos_para_remover: List[str] = []
        for v_id in self._veiculos_emergencia_ativos:
            try:
                proximos_tls = traci.vehicle.getNextTLS(v_id)
            except Exception:
                veiculos_para_remover.append(v_id)
                continue

            abertos_em_cascata = 0
            for tls_id, tls_index, distancia, _estado in proximos_tls:
                if distancia > self.emergency_green_wave_distance:
                    break
                if abertos_em_cascata >= self.emergency_green_wave_max_intersections:
                    break

                agent = self.intersections.get(tls_id)
                if agent is None:
                    continue

                fase_alvo = agent.find_phase_for_link_index(int(tls_index))
                if fase_alvo is None:
                    # Fallback via lista de faixas controladas pelo semáforo
                    try:
                        faixas_ctrl = traci.trafficlight.getControlledLanes(tls_id)
                        if 0 <= int(tls_index) < len(faixas_ctrl):
                            fase_alvo = agent.find_phase_for_lane(faixas_ctrl[int(tls_index)])
                    except Exception:
                        fase_alvo = None

                if fase_alvo is not None:
                    prev = self._emergencia_green_wave.get(tls_id)
                    # Em caso de múltiplas emergências competindo pelo mesmo cruzamento, prioriza a mais próxima
                    if prev is None or distancia < prev[0]:
                        self._emergencia_green_wave[tls_id] = (float(distancia), fase_alvo)
                    abertos_em_cascata += 1

        for v_id in veiculos_para_remover:
            self._veiculos_emergencia_ativos.discard(v_id)

    def calculate_g(self, state: FactoredState, phase: PhaseDefinition) -> float:
        """
        Cálculo de g(n) - Custo Real:
        Ref.: Página 7 - 'g(n) - Custo Real: Será o tempo acumulado, representa o custo exato
        já sofrido pelo sistema. É a soma do tempo de espera em segundos de todos os veículos
        atualmente retidos na via de aproximação.'
        """
        if not state.sensor_healthy:
            return 0.0

        return sum(state.waiting_times.get(lane_id, 0.0) for lane_id in phase.active_lanes)

    def calculate_poisson_arrivals(self, agent: TrafficLightAgent, phase: PhaseDefinition) -> float:
        """
        Número esperado de chegadas segundo a Distribuição de Poisson no horizonte T:
        N_est(n) = sum_{lane in phase} (lambda_lane * T).
        Ref.: Página 7 - 'h(n) = lambda * T (sendo lambda a taxa média histórica daquela via).'
        """
        arrivals = 0.0
        for l_id in phase.active_lanes:
            lane = agent.lanes.get(l_id)
            if lane:
                arrivals += lane.arrival_rate_lambda * self.prediction_horizon_T
        return arrivals

    def calculate_h(self, agent: TrafficLightAgent, state: FactoredState, phase: PhaseDefinition) -> float:
        """
        Cálculo de h(n) - Custo Estimado / Sensor Virtual de Poisson em segundos-veículo:
        Ref.: Página 7 - 'h(n) = lambda * T (sendo lambda a taxa média histórica daquela via).'

        Conversão dimensional coerente com g(n) (veíc·s):
        Em um processo de chegadas de Poisson homogêneo durante [0, T], as N_est = lambda * T
        chegadas previstas distribuem-se uniformemente na janela, acumulando espera média
        projetada de T / 2 segundos por veículo:
            h_eq(n) = (lambda * T) * (T / 2)
        Isso equilibra diretamente a escala entre alpha * g(n) e beta * h(n).
        """
        arrivals = self.calculate_poisson_arrivals(agent, phase)
        # Espera projetada equivalente em segundos-veículo no horizonte T
        expected_wait_per_arrival = 0.5 * self.prediction_horizon_T
        h_equiv = arrivals * expected_wait_per_arrival

        if not state.sensor_healthy:
            return h_equiv

        has_active_traffic = any(
            state.vehicle_counts.get(l_id, 0) > 0 or state.waiting_times.get(l_id, 0.0) > 0.0
            for l_id in phase.active_lanes
        )

        # Se a via está completamente deserta na malha, modera o h(n) para não criar 'verde fantasma'
        if not has_active_traffic:
            return h_equiv * self.idle_h_damping

        return h_equiv

    def calculate_p(self, agent: TrafficLightAgent, phase: PhaseDefinition, traci: Any) -> float:
        """
        Cálculo de p(n) - Penalidade de Risco de Queue Spillback:
        Ref.: Páginas 7 e 8 - 'Ocupação = (Nº de veículos x Comprimento médio) / Comprimento total destino.'
        """
        max_penalty = 0.0

        for l_id in phase.active_lanes:
            lane = agent.lanes.get(l_id)
            if not lane or not lane.destination_lane_id:
                continue

            dest_id = lane.destination_lane_id
            try:
                num_vehs = traci.lane.getLastStepVehicleNumber(dest_id)
                # Usa cache para o comprimento da via (não muda durante a simulação)
                if dest_id not in agent._cache_comprimento_destino:
                    agent._cache_comprimento_destino[dest_id] = traci.lane.getLength(dest_id)
                dest_len = agent._cache_comprimento_destino[dest_id]
            except Exception:
                continue

            if dest_len > 0:
                occupancy = min(1.0, (num_vehs * lane.avg_vehicle_length) / dest_len)

                if occupancy >= self.spillback_threshold:
                    excess = (occupancy - self.spillback_threshold) / (1.0 - self.spillback_threshold + 1e-5)
                    penalty = 100.0 * (excess ** 2)
                    max_penalty = max(max_penalty, penalty)

        return max_penalty

    def calculate_active_flow_bonus(
        self,
        state: FactoredState,
        phase: PhaseDefinition,
        spillback_penalty: float,
    ) -> float:
        """
        Calcula o fator de proteção ao escoamento ativo (pelotão em movimento) para a fase
        verde atual. Como traci.lane.getWaitingTime() zera assim que os carros aceleram
        (v > 0.1 m/s), este termo evita cortes prematuros no meio de um pelotão sem
        interferir na eliminação de verde ocioso (quando moving_counts == 0, retorna 0.0)
        e é suspenso caso exista risco de queue spillback (spillback_penalty > 0).
        """
        if not state.sensor_healthy or spillback_penalty > 0.0:
            return 0.0
        if phase.phase_index != state.current_phase_index or state.current_phase != PhaseColor.GREEN:
            return 0.0

        moving_vehs = sum(state.moving_counts.get(l_id, 0) for l_id in phase.active_lanes)
        if moving_vehs <= 0:
            return 0.0

        effective_moving = min(moving_vehs, self.max_platoon_vehicles)
        return effective_moving * self.active_flow_bonus_per_vehicle

    def evaluate_f(
        self,
        agent: TrafficLightAgent,
        state: FactoredState,
        phase: PhaseDefinition,
        traci: Any,
    ) -> float:
        """
        Função de Avaliação e Escolha f(n) (A* Adaptado):
        Ref.: Página 7 - 'f(n) = alpha * g(n) + beta * h(n) - gamma * p(n)'
        """
        h_val = self.calculate_h(agent, state, phase)

        # Em falha de sensor no modo probabilístico, utiliza apenas o sensor virtual de Poisson
        if not state.sensor_healthy:
            return self.beta * h_val

        g_val = self.calculate_g(state, phase)
        p_val = self.calculate_p(agent, phase, traci)
        flow_bonus = self.calculate_active_flow_bonus(state, phase, p_val)

        return (self.alpha * g_val) + (self.beta * h_val) - (self.gamma * p_val) + flow_bonus

    def _decide_degraded_phase(
        self,
        agent: TrafficLightAgent,
        state: FactoredState,
        traci: Any,
    ) -> int:
        """
        Executa a política de Degradação Graciosa explícita em dois níveis [Páginas 6 e 8]:
          1. PROBABILISTIC: usa evaluate_f() (que reduz para beta * h(n) via Poisson) para
             distribuir o tempo de verde proporcionalmente à demanda histórica esperada de cada fase,
             respeitando estritamente min_green_time e max_green_time.
          2. FIXED_TIME: inobservabilidade total; utiliza o plano determinístico de tempo fixo.
        """
        mode = state.degradation_mode or self.degradation_mode

        if mode == DegradationMode.FIXED_TIME:
            current_def = agent._get_phase_def(agent.current_phase_index)
            is_arterial = current_def.is_main_avenue if current_def else False
            limit = self.fixed_time_fallback["arterial"] if is_arterial else self.fixed_time_fallback["cross"]
            limit = max(agent.min_green_time, min(agent.max_green_time, limit))
            if state.elapsed_time_in_phase >= limit:
                return agent.get_next_sequential_phase_index()
            return agent.current_phase_index

        # Modo PROBABILISTIC (Sensor Virtual de Poisson via evaluate_f -> beta * h(n))
        if len(agent.phases) <= 1:
            return agent.current_phase_index

        prob_scores = {
            p.phase_index: max(0.0, self.evaluate_f(agent, state, p, traci))
            for p in agent.phases
        }
        total_score = sum(prob_scores.values())
        cycle_budget = self.fixed_time_fallback["arterial"] + self.fixed_time_fallback["cross"]

        if total_score > 0.0:
            share = prob_scores.get(agent.current_phase_index, 0.0) / total_score
            allocated_green = max(agent.min_green_time, min(agent.max_green_time, share * cycle_budget))
        else:
            allocated_green = agent.min_green_time

        if state.elapsed_time_in_phase >= allocated_green or agent.must_switch_phase():
            return agent.get_next_sequential_phase_index()

        return agent.current_phase_index

    def decide_phase(self, intersection_id: str, traci: Any) -> int:
        """
        Tomada de decisão da Central a cada ciclo.
        """
        agent = self.intersections[intersection_id]

        # Se o semáforo está em transição amarela ou possui apenas 1 fase verde, mantém estado atual
        if agent.in_transition or len(agent.phases) <= 1:
            return agent.current_phase_index

        state = agent.perceive(traci, self._veiculos_emergencia_ativos)

        # 1. Prioridade Absoluta de Emergência (Local + Limpeza de Via em Cascata / Green Wave) [Páginas 6 e 8]
        if state.emergency_present and state.emergency_lane_id:
            fase_local = agent.find_phase_for_lane(state.emergency_lane_id)
            if fase_local is not None:
                return fase_local

        green_wave_req = self._emergencia_green_wave.get(intersection_id)
        if green_wave_req is not None:
            _dist, fase_cascata = green_wave_req
            return fase_cascata

        # 2. Restrições de Segurança (Verde Mínimo Obrigatório de 10s) [Página 7]
        if not agent.can_switch_phase():
            return agent.current_phase_index

        # 3. Degradação Graciosa (Modo Probabilístico via Poisson OU Tempo Fixo de Contingência) [Páginas 6 e 8]
        if not state.sensor_healthy:
            return self._decide_degraded_phase(agent, state, traci)

        # 4. Cálculo Heurístico f(n) e Eliminação de Tempos Verdes Ociosos [Páginas 7 e 10]
        current_phase_def = agent._get_phase_def(agent.current_phase_index)
        current_g = self.calculate_g(state, current_phase_def) if current_phase_def else 0.0

        # Quantidade total de veículos trafegando ou parados nas faixas da fase verde atual
        veiculos_ativos_fase_atual = (
            sum(state.vehicle_counts.get(l_id, 0) for l_id in current_phase_def.active_lanes)
            if current_phase_def
            else 0
        )

        scores: Dict[int, float] = {}
        for p in agent.phases:
            scores[p.phase_index] = self.evaluate_f(agent, state, p, traci)

        best_target_phase = max(scores, key=lambda idx: scores[idx])

        # A: Teto Máximo de Segurança (60s) [Página 7]
        if agent.must_switch_phase():
            other_phases = [p.phase_index for p in agent.phases if p.phase_index != agent.current_phase_index]
            if other_phases:
                return max(other_phases, key=lambda idx: scores.get(idx, -float("inf")))
            return agent.get_next_sequential_phase_index()

        # B: Eliminação de Verde Ocioso (Página 10)
        # Só considera ocioso se não houver fila (current_g == 0) E não houver carros passando na aproximação
        if current_g == 0.0 and veiculos_ativos_fase_atual == 0:
            demands = {
                p.phase_index: self.calculate_g(state, p)
                for p in agent.phases
                if p.phase_index != agent.current_phase_index
            }
            max_other_demand = max(demands.values()) if demands else 0.0

            if max_other_demand > 0.0:
                best_demanded = max(demands, key=lambda idx: demands[idx])
                return best_demanded

            # Se ninguém tem fila parada, mas outra fase tem veículos se aproximando, cede passagem
            approaching_other = {
                p.phase_index: sum(state.vehicle_counts.get(l_id, 0) for l_id in p.active_lanes)
                for p in agent.phases
                if p.phase_index != agent.current_phase_index
            }
            if approaching_other and max(approaching_other.values()) > 0:
                return max(approaching_other, key=lambda idx: approaching_other[idx])

        # C: Regra Padrão A* por Criticidade f(n) com histerese configurável
        current_score = scores.get(agent.current_phase_index, 0.0)
        target_score = scores.get(best_target_phase, 0.0)

        if best_target_phase != agent.current_phase_index and target_score > (current_score + self.switch_margin):
            return best_target_phase

        return agent.current_phase_index

    def step(self, delta_time: float, traci: Any) -> None:
        """
        Ciclo de coordenação síncrona executado imediatamente após traci.simulationStep().

        Ordem corrigida de execução:
        1. Atualiza o temporizador dos agentes locais com o delta_time recém-simulado
           e conclui transições amarelas que atingiram exatamente self.yellow_time (3s).
        2. Atualiza o registro global de emergências e o mapa de Green Wave em cascata.
        3. Delibera a próxima fase (decide_phase) e aplica o comando (apply_command),
           sem incrementar novamente o temporizador no mesmo tick em que uma transição começa.
        """
        for agent in self.intersections.values():
            agent.step(delta_time, traci)

        # Atualiza lista de viaturas/ambulâncias e onda verde em cascata uma única vez por step global
        self._atualizar_registro_emergencias(traci)

        for intersection_id, agent in self.intersections.items():
            target_phase = self.decide_phase(intersection_id, traci)
            agent.apply_command(target_phase, traci)
