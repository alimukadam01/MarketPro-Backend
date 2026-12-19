"""
The khaata engine's two registries (khaata engine plan, section 3).

    types.TYPES      every transaction type that sits on a khaata without
                     naming a document: its side, its effect, its kind and
                     who owns it (the person, or one role)
    sources.SOURCES  every kind of document a khaata is built from: its
                     side, and how to reach the person behind it

A new role adds its documents to SOURCES and its types to TYPES; the engine
(accounts.settlement) is not edited.

Kept free of imports: accounts.models reads types.TYPES, so nothing here may
import a model at load time.
"""
