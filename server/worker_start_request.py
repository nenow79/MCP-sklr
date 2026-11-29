"""Niezmienny opis startu przygotowywanego do ręcznej zgody."""
from dataclasses import dataclass, field
from pathlib import Path

from roots import MODES
from server.worker_research_scope import ResearchScope


@dataclass(frozen=True)
class WorkerVariant:
    launcher_model: str
    label: str


DEFAULT_MODEL = 'flash'
_VARIANTS = {
    'flash': WorkerVariant('flash', 'DeepSeek Flash'),
    'pro': WorkerVariant('pro', 'DeepSeek Pro'),
}


class InvalidWorkerModel(ValueError):
    pass


def worker_variant(model):
    if type(model) is not str or model not in _VARIANTS:
        raise InvalidWorkerModel('Wybierz model flash albo pro.')
    return _VARIANTS[model]


def _workdir(roots, alias):
    root = roots.resolve(alias)
    if root.alias != alias or root.mode != 'rw':
        raise ValueError('Start workera wymaga jawnego roota rw.')
    path = Path(root.path).resolve(strict=True)
    if not path.is_dir():
        raise ValueError('Root workera nie wskazuje katalogu.')
    return path


@dataclass(frozen=True)
class WorkerStartRequest:
    root_alias: str
    workdir: Path
    brief: str = field(repr=False)
    variant: WorkerVariant
    research_scope: ResearchScope | None = None

    def resolve_workdir(self, roots):
        if self.research_scope is not None:
            self.research_scope.verify(roots)
            return self.research_scope.path
        current = _workdir(roots, self.root_alias)
        if current != self.workdir:
            raise ValueError('Katalog roota zmienił się; wymagana nowa zgoda.')
        return current


def prepare_worker_start_request(roots, *, root_alias, brief, model=DEFAULT_MODEL,
                                 mode='write', subpath=None):
    variant = worker_variant(model)
    if type(root_alias) is not str or not root_alias.strip():
        raise ValueError('Wskaż jawny alias roota.')
    if type(brief) is not str or not brief.strip() or '\x00' in brief:
        raise ValueError('Brief musi być niepustym tekstem bez NUL.')
    if mode == 'write' and subpath is None:
        return WorkerStartRequest(root_alias, _workdir(roots, root_alias), brief, variant)
    if mode != 'research':
        raise ValueError('Wybierz tryb write lub research. Podkatalog podaj tylko w research.')
    root = roots.resolve(root_alias)
    if root.alias != root_alias or root.mode not in MODES:
        raise ValueError('Research wymaga jawnego roota bieżącej sesji.')
    try:
        scope = ResearchScope.pin(root, subpath)
    except OSError as exc:
        raise ValueError('Katalog research jest niedostępny.') from exc
    return WorkerStartRequest(root_alias, scope.path, brief, variant, research_scope=scope)
