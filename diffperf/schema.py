"""Standard JSON contract schemas for DiffPerf (Oracle Provider, Actual Provider, Ledger, Probes)."""

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


SCHEMA_VERSION = "1.0"


@dataclass
class OracleNodeRecord:
    """Single operator node exported by the Oracle Provider (LLMCompass)."""

    name: str
    exec_stream: str  # "matrix" or "vector"
    deps: List[str] = field(default_factory=list)
    family: str = "other"
    serial_cycles: int = 0
    pipelined_cycles: int = 0
    matrix_ideal_cycles: Optional[int] = None
    pre_convert_cycles: int = 0
    post_convert_cycles: int = 0
    l2_moved_bytes: int = 0
    l3_moved_bytes: int = 0
    dram_moved_bytes: int = 0
    repeat: int = 1
    source_category: Optional[str] = None
    mapping: Dict[str, Any] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OracleSnapshot:
    """Standard Oracle contract exported by LLMCompass (or adapted from compare CSV)."""

    schema_version: str = SCHEMA_VERSION
    provider: str = "LLMCompass"
    run_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    nodes: List[OracleNodeRecord] = field(default_factory=list)
    e2e_serial_cycles: int = 0
    e2e_async_cycles: int = 0
    hardware_bw: Dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "OracleSnapshot":
        nodes = [OracleNodeRecord(**n) for n in data.get("nodes", [])]
        return cls(
            schema_version=data.get("schema_version", SCHEMA_VERSION),
            provider=data.get("provider", "LLMCompass"),
            run_id=data.get("run_id", ""),
            metadata=dict(data.get("metadata", {})),
            nodes=nodes,
            e2e_serial_cycles=int(data.get("e2e_serial_cycles", 0)),
            e2e_async_cycles=int(data.get("e2e_async_cycles", 0)),
            hardware_bw=dict(data.get("hardware_bw", {})),
        )


@dataclass
class ActualRecord:
    """Single node or aggregated category measurement exported by Actual Provider (XSAI)."""

    name: str
    actual_cycles: int
    timing_boundary: str = "GGML node"
    exec_stream: str = "vector"
    member_nodes: List[str] = field(default_factory=list)
    member_weights: List[float] = field(default_factory=list)
    substage_cycles: Dict[str, int] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ActualSnapshot:
    """Standard Actual contract exported by XSAI / llama.cpp (or adapted from compare CSV)."""

    schema_version: str = SCHEMA_VERSION
    provider: str = "XSAI"
    run_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    records: List[ActualRecord] = field(default_factory=list)
    e2e_actual_cycles: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ActualSnapshot":
        records = [ActualRecord(**r) for r in data.get("records", [])]
        return cls(
            schema_version=data.get("schema_version", SCHEMA_VERSION),
            provider=data.get("provider", "XSAI"),
            run_id=data.get("run_id", ""),
            metadata=dict(data.get("metadata", {})),
            records=records,
            e2e_actual_cycles=int(data.get("e2e_actual_cycles", 0)),
        )


@dataclass
class AlignedNode:
    """1-to-1 aligned node in the runtime DAG combining Oracle and Actual cycles."""

    name: str
    exec_stream: str
    deps: List[str]
    family: str
    source_category: str
    timing_boundary: str
    actual_cycles: int
    oracle_serial_cycles: int
    oracle_pipelined_cycles: int
    headroom_serial_cycles: int
    headroom_pipelined_cycles: int
    actual_over_serial: float
    actual_over_pipelined: float
    matrix_ideal_cycles: Optional[int] = None
    pre_convert_cycles: int = 0
    post_convert_cycles: int = 0
    l2_moved_bytes: int = 0
    l3_moved_bytes: int = 0
    dram_moved_bytes: int = 0
    mapping: Dict[str, Any] = field(default_factory=dict)
    substage_cycles: Dict[str, int] = field(default_factory=dict)
    is_disaggregated_from_category: bool = False


@dataclass
class AlignedSnapshot:
    """Step 1 output: validated 1-to-1 DAG snapshot ready for Step 2 ranking and Step 3 audit."""

    schema_version: str = SCHEMA_VERSION
    run_id: str = ""
    oracle_metadata: Dict[str, Any] = field(default_factory=dict)
    actual_metadata: Dict[str, Any] = field(default_factory=dict)
    hardware_bw: Dict[str, float] = field(default_factory=dict)
    nodes: List[AlignedNode] = field(default_factory=list)
    categories: List[Dict[str, Any]] = field(default_factory=list)
    validation: Dict[str, Any] = field(default_factory=dict)
    e2e_actual_cycles: int = 0
    e2e_oracle_serial_cycles: int = 0
    e2e_oracle_async_cycles: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AlignedSnapshot":
        nodes = [AlignedNode(**n) for n in data.get("nodes", [])]
        return cls(
            schema_version=data.get("schema_version", SCHEMA_VERSION),
            run_id=data.get("run_id", ""),
            oracle_metadata=dict(data.get("oracle_metadata", {})),
            actual_metadata=dict(data.get("actual_metadata", {})),
            hardware_bw=dict(data.get("hardware_bw", {})),
            nodes=nodes,
            categories=list(data.get("categories", [])),
            validation=dict(data.get("validation", {})),
            e2e_actual_cycles=int(data.get("e2e_actual_cycles", 0)),
            e2e_oracle_serial_cycles=int(data.get("e2e_oracle_serial_cycles", 0)),
            e2e_oracle_async_cycles=int(data.get("e2e_oracle_async_cycles", 0)),
        )


@dataclass
class ProbeRequest:
    """Standardized on-demand instrumentation request sent to LLMCompass or XSAI."""

    probe_id: str
    run_id: str
    target: str
    stage: str  # "MODEL", "SW", or "HW"
    provider: str  # "LLMCompass" or "XSAI"
    reason: str
    requested_fields: List[str] = field(default_factory=list)
    suggested_commands: List[str] = field(default_factory=list)
    status: str = "OPEN"  # "OPEN" or "FULFILLED"
    result_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProbeRequest":
        return cls(**data)
