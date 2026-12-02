"""Source file extensions by language."""

from pathlib import PurePosixPath

SOURCE_EXTENSIONS = {
    'python': {'.py', '.pyi', '.pyw'},
    'cython': {'.pyx', '.pxd', '.pxi'},
    'javascript': {'.js', '.jsx', '.mjs', '.cjs'},
    'typescript': {'.ts', '.tsx', '.mts', '.cts'},
    'c': {'.c', '.h'},
    'cpp': {'.cc', '.cpp', '.cxx', '.c++', '.hh', '.hpp', '.hxx', '.h++', '.inl', '.ipp', '.tpp', '.ixx', '.cppm'},
    'cuda': {'.cu', '.cuh'},
    'rust': {'.rs'},
    'go': {'.go'},
    'ruby': {'.rb'},
    'java': {'.java'},
    'php': {'.php'},
    'fortran': {'.f', '.for', '.f77', '.f90', '.f95', '.f03', '.f08', '.fpp'},
    'shell': {'.sh', '.bash', '.zsh', '.ksh', '.csh', '.tcsh', '.fish'},
}
_EXTENSIONS = frozenset().union(*SOURCE_EXTENSIONS.values())


def source_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in _EXTENSIONS
