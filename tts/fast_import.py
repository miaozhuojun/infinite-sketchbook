"""transformers 的懒加载表存一份在磁盘上，每个进程不再重扫。

transformers 一载入就把自己 2800 多个源文件挨个打开、读一遍，拼出懒加载表（`define_import_structure`），
`transformers.models` 载入时又扫一遍。Qwen3 的配音、识别、对齐都用它的分词器，躲不开。
本机每打开一个文件杀毒软件都要扫一下（约 80 毫秒），一个进程光扫这一步就要 6 分钟：2026-12-10 实测载 Qwen3-ASR 366 秒，
其中读权重不到 1 秒。配音、旁白检查各是一个进程，每轮都要重扫；E09 句子全走缓存，主讲配音还要 12 分钟，多半花在这里。

这里在 `transformers.utils.import_utils` 载入时给 `define_import_structure` 包一层：扫出来的表存进虚拟环境的
`transformers-import-cache/`，transformers 的文件没变（按 mtime）就直接读。存、读失败都退回原来的扫法，不影响结果。
在载入 mlx_audio、transformers 之前 `import fast_import`。
"""
import functools
import hashlib
import importlib.abc
import importlib.machinery
import os
import pickle
import sys

_TARGET = "transformers.utils.import_utils"
CACHE_DIR = os.path.join(sys.prefix, "transformers-import-cache")


def _patch(mod):
    inner = getattr(mod, "define_import_structure", None)
    if inner is None:
        return
    inner = getattr(inner, "__wrapped__", inner)  # 原来那层 lru_cache 只管本进程
    pkg = os.path.dirname(os.path.dirname(mod.__file__))
    try:  # 装了别的版本，这两个文件一定被重写；models/ 下增删了模型，这个目录的 mtime 会变
        stamp = ":".join(str(os.path.getmtime(f)) for f in (os.path.join(pkg, "__init__.py"), mod.__file__, os.path.join(pkg, "models")))
    except OSError:
        return

    @functools.lru_cache
    def define_import_structure(module_path, prefix=None):
        key = hashlib.sha1(f"{stamp}|{os.fspath(module_path)}|{prefix}".encode()).hexdigest()
        path = os.path.join(CACHE_DIR, key + ".pkl")
        try:
            with open(path, "rb") as f:
                return pickle.load(f)
        except Exception:
            pass
        out = inner(module_path, prefix)
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"  # 几个进程同时载入时各写各的，再整个换上去
            with open(tmp, "wb") as f:
                pickle.dump(out, f)
            os.replace(tmp, path)
        except Exception:
            pass
        return out

    define_import_structure.__wrapped__ = inner
    mod.define_import_structure = define_import_structure


class _Hook(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name != _TARGET:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            try:
                _patch(module)
            except Exception:
                pass

        spec.loader.exec_module = exec_module
        return spec


if _TARGET not in sys.modules and not any(isinstance(h, _Hook) for h in sys.meta_path):
    sys.meta_path.insert(0, _Hook())
