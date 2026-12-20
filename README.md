**modwrap** is a pure Python 3.11+ utility that lets you dynamically load and execute functions from any Python module, and checks the requirements a module declares before running it. Its only dependency is [`packaging`](https://pypi.org/project/packaging/), the PyPA reference implementation of the Python packaging standards.

Loaded modules are trusted local code, not sandboxed extensions: loading a module executes its top-level code in the current interpreter.

## Installation

Install directly from [PyPI](https://pypi.org/project/modwrap/):
```shell
pip install modwrap
```

Or add it to a project with `poetry`:
```shell
poetry add modwrap
```

## Development

```shell
uv sync
uv run pytest
```

## Programmatic Usage

Use `modwrap` in your Python code to load modules, introspect callable signatures, and execute functions dynamically:

### Basic Usage

```python
from modwrap import ModuleWrapper

wrapper = ModuleWrapper("./examples/shell.py")

# Load and call a function
func = wrapper.get_callable("execute")
result = func(command="whoami")
print(result)

# Access the raw module object
mod = wrapper.module
print(mod.execute("whoami"))
```

### Signature Validation

Validate function signatures with type checking:

```python
# Validate with type hints
wrapper.validate_signature("execute", {"command": str, "timeout": float})

# Or use the non-raising version
if wrapper.has_signature("execute", {"command": str}):
    func = wrapper.get_callable("execute")
    result = func(command="ls")
```

Validate only argument names (no type checking):

```python
# Validate argument names only
wrapper.validate_args("execute", ["command", "timeout"])

# Or use the non-raising version
if wrapper.has_args("execute", ["command", "timeout"]):
    func = wrapper.get_callable("execute")
    result = func(command="ls", timeout=30)
```

### Declaring Requirements (PEP 723)

A module can declare what it needs to run in an [inline script metadata](https://packaging.python.org/en/latest/specifications/inline-script-metadata/) block:

```python
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pyyaml>=6",
#   "opencv-python",
# ]
# ///

import yaml
import cv2
```

Before executing the module, `ModuleWrapper` checks the block against the running interpreter and its installed distributions. Environment markers, version specifiers and extras are all taken into account. If anything is unmet, the module is **not executed** and `UnsatisfiedRequirementsError` (a subclass of `ImportError`) is raised, listing each unmet requirement with its exact specifier:

```python
from modwrap import ModuleWrapper, UnsatisfiedRequirementsError

try:
    wrapper = ModuleWrapper("./plugins/vision.py")
except UnsatisfiedRequirementsError as exc:
    print(exc)
    # /plugins/vision.py declares requirements the running environment does not satisfy:
    #   pyyaml>=6: not installed
    #   opencv-python: not installed
    exc.unsatisfied       # tuple of UnsatisfiedRequirement(requirement, reason, installed)
    exc.requires_python   # the unmet requires-python specifier, or None
```

modwrap never installs anything and never modifies the environment: installing is left to the operator. Pass `check_requirements=False` to load regardless.

The parsed block is available as `wrapper.script_metadata` (`None` without a block), with `dependencies`, `requires_python` and the `[tool]` table. It can also be read without loading the module:

```python
from modwrap import read_script_metadata

meta = read_script_metadata(source)
meta.python_satisfied()           # True / False
meta.unsatisfied_dependencies()   # [] when everything is installed
```

A malformed block raises `ScriptMetadataError` (a subclass of `ValueError`). Malformed means two `script` blocks, invalid TOML, a dependency that isn't valid PEP 508, or a `requires-python` that isn't a valid PEP 440 specifier.

### Dependency Analysis

Every module can be analysed, with or without a PEP 723 block. Create the wrapper with `load=False` to inspect the module before any of its code runs. This works even for a module that could not be loaded at all:

```python
wrapper = ModuleWrapper("./plugins/vision.py", load=False)
deps = wrapper.get_dependencies()   # executes nothing

if not deps["missing"] and not deps["unsatisfied"]:
    wrapper.load()                  # checks declared requirements, then executes
```

The module is also loaded on first access to anything that needs it, such as `wrapper.module` or `get_callable()`. `list_modules()` and `iter_modules()` accept the same `load`, `check_requirements` and `allow_large_file` options.

The analysis returns:

```python
deps = wrapper.get_dependencies()

deps["stdlib"]       # imported standard library modules
deps["third_party"]  # other imported modules that can be found
deps["missing"]      # imported modules that cannot be found
deps["declared"]     # requirements from the PEP 723 block
deps["unsatisfied"]  # declared requirements the environment does not satisfy
```

`stdlib`, `third_party` and `missing` come from static analysis and hold *import* names (`yaml`, `cv2`). These are not always the names you install (`pyyaml`, `opencv-python`), so treat `missing` as a hint. `declared` and `unsatisfied` are authored *distribution* requirements, as written in the PEP 723 block.

When loading fails because an import cannot be found, Python reports only the first one. modwrap raises `MissingImportsError` (a subclass of `ModuleNotFoundError`) listing every import of the module that cannot be found:

```python
from modwrap import MissingImportsError

try:
    ModuleWrapper("./plugins/vision.py")
except MissingImportsError as exc:
    exc.missing   # ('cv2', 'yaml')
    exc.name      # 'cv2', the import that failed
```

If the failing import comes from an installed package's own dependencies, rather than from the module itself, the original `ModuleNotFoundError` is raised unchanged.

Modules sitting next to the loaded file (`import helper` with `helper.py` alongside) are only importable if that directory is on `sys.path`. Unlike running a file as a script, modwrap does not add it, so they are reported as `missing`. The error lists them in `exc.siblings`. To allow such imports, add the directory to `sys.path` before loading; they are then reported as found.

A `# /// script` block only counts when it is written as comments starting in the first column. An example block inside a docstring or other string is ignored.

### Introspection

```python
# Get function signature details
sig = wrapper.get_signature("execute")
print(sig)  # {'command': {'type': 'str', 'default': None}, ...}

# Get docstrings
doc = wrapper.get_doc("execute")  # Full docstring
summary = wrapper.get_doc_summary("execute")  # First line only

# Check if callable exists
if wrapper.has_callable("execute"):
    print("Function exists!")

# Get classes from module
cls = wrapper.get_class("MyClass")  # Get specific class
cls = wrapper.get_class(must_inherit=BaseClass)  # Get class by inheritance
```

### Working with Classes

```python
# Load and call class methods
wrapper.get_callable("MyClass.method_name")

# Get a class and instantiate it
MyClass = wrapper.get_class("MyClass")
instance = MyClass()
```

### Utility Functions

Discover all modules in a directory:

```python
from modwrap import list_modules, iter_modules

# Get all modules as a list
modules = list_modules("./my_modules")
for wrapper in modules:
    print(wrapper.name)

# Or iterate lazily (memory efficient)
for wrapper in iter_modules("./my_modules"):
    if wrapper.has_callable("main"):
        wrapper.get_callable("main")()
```

