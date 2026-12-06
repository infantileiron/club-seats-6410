"""场刊查询子系统的稳定导入入口（兼容别名）。

主实现位于 :mod:`app.programs`；本模块把最常用的类与函数再导出，便于
``from app.program_guide import ProgramGuide`` 之类的调用方直接使用。
"""

from app.programs import (
    CLARIFICATION,
    ENTRY_MISSING,
    FILM_A,
    FILM_B,
    NO_RECORD,
    NO_SCREENING,
    SCREENING,
    SPRING,
    SUMMER,
    SWAP_ABORTED,
    SWAP_COMPLETED,
    SWAP_INTERRUPTED,
    SWAP_STAGED,
    SWAP_SWAPPING,
    ProgramCatalog,
    ProgramGuide,
    ProgramService,
    Programs,
    demo_report,
    evaluate_query,
    normalize_film,
    normalize_issue,
    normalize_title,
)

__all__ = [
    "ProgramService", "ProgramGuide", "ProgramCatalog", "Programs",
    "demo_report", "evaluate_query", "normalize_title", "normalize_issue",
    "normalize_film", "SPRING", "SUMMER", "FILM_A", "FILM_B",
    "SCREENING", "NO_SCREENING", "CLARIFICATION", "NO_RECORD", "ENTRY_MISSING",
    "SWAP_STAGED", "SWAP_SWAPPING", "SWAP_INTERRUPTED", "SWAP_COMPLETED", "SWAP_ABORTED",
]
