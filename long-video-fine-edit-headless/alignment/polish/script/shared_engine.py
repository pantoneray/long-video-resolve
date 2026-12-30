"""Load tested engine files by absolute path, avoiding adapter name collisions."""
import importlib.util
from pathlib import Path
import sys


def load_engine(filename):
    directory = (Path(sys._MEIPASS) / "shared_ctc" if getattr(sys, "frozen", False)
                 else Path(__file__).resolve().parents[2] / "arabic/script")
    if not (directory / filename).is_file():
        raise RuntimeError(f"Missing shared CTC engine: {directory / filename}")
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
    name = "_shared_arabic_" + Path(filename).stem
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, directory / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]
