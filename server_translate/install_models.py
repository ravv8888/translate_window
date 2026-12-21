"""Pobiera i instaluje modele Argos Translate.

Użycie:
    .venv/bin/python install_models.py en pl          # en->pl i pl->en
    .venv/bin/python install_models.py en pl de       # wszystkie pary pomiędzy podanymi językami (przez en)
"""
import sys
from itertools import permutations

import argostranslate.package


def main(langs: list[str]) -> None:
    argostranslate.package.update_package_index()
    available = argostranslate.package.get_available_packages()
    installed = {(p.from_code, p.to_code) for p in argostranslate.package.get_installed_packages()}

    wanted = set()
    for a, b in permutations(set(langs), 2):
        if any(p.from_code == a and p.to_code == b for p in available):
            wanted.add((a, b))
        else:  # brak bezpośredniej pary -> pivot przez angielski
            wanted.update({(a, "en"), ("en", b)} - {(a, a), (b, b)})

    for a, b in sorted(wanted - installed):
        pkg = next((p for p in available if p.from_code == a and p.to_code == b), None)
        if pkg is None:
            print(f"!! Brak pakietu {a}->{b}")
            continue
        print(f"Instaluję {a}->{b} ...")
        argostranslate.package.install_from_path(pkg.download())
    print("Gotowe.")


if __name__ == "__main__":
    main(sys.argv[1:] or ["en", "pl"])
