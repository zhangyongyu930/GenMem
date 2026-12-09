"""GenMem: a declarative (YAML) language and execution engine for agent memory systems."""
from .engine import Engine, GenMemError, OperationError, OperationStalled, OperationTimeout, open_system
from .providers import MockLLM, HashEmbedding
from .spec import SpecError, System, load_system, parse_system, load_yaml_text

__all__ = [
    "Engine", "GenMemError", "OperationError", "OperationStalled", "OperationTimeout", "open_system",
    "MockLLM", "HashEmbedding", "SpecError", "System", "load_system", "parse_system", "load_yaml_text",
]
__version__ = "0.1.0"
