"""Connectors to client systems (CRM, ERP, ticketing, documents).

Every module in this folder is loaded automatically, and each registers its tools on import.
To add one: ``agentplatform tool new <name> --owner <you>``. The contract harness tests it with
no test file to write.
"""

import importlib
import pkgutil

for _module in pkgutil.iter_modules(__path__):
    importlib.import_module(f"{__name__}.{_module.name}")
