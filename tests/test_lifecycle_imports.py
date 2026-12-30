import os
from pathlib import Path
import subprocess
import sys


def test_core_imports_without_web_or_infrastructure_modules():
    code = '''
import importlib.abc
import sys
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in {'flask', 'docker', 'redis', 'rq', 'openai'}:
   raise AssertionError('Forbidden core dependency: ' + fullname)
sys.meta_path.insert(0, Block())
import forge.models
import forge.lifecycle
import forge.lifecycle.execution
assert 'flask' not in sys.modules
'''
    subprocess.run([sys.executable, '-B', '-c', code], check=True, timeout=10,
                   cwd=Path(__file__).resolve().parents[1], env=os.environ.copy())
