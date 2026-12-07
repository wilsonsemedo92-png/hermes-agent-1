"""Contrat du garde memoire des services Hermes (``scripts/wroom/hermes-mem-guard.sh``).

Le garde lit ``memory.stat: anon`` — la memoire ANONYME du cgroup, c.-a-d. les pages
reellement possedees par les processus — et non ``memory.current``, qui inclut le page
cache du systeme de fichiers (``file``) et le slab (``kernel``). Une mesure du
07/12/2026 l'a montre : ``hermes-gateway.service`` a 909 Mo de ``memory.current`` pour
seulement 216 Mo d'``anon`` et 526 Mo de ``file``. Un garde qui compare ``memory.current``
au MemoryHigh declenche donc sur du cache recuperable (un ``memory.reclaim`` de 300 Mo
fait tomber le cgroup sans tuer un process) : c'est un faux positif couteux.

Les tests ci-dessous prouvent, sans redemarrer aucun service et sans dependre du cgroup
reel de la machine, que :
- `anon` sous le seuil ne declenche pas, meme quand `file` est enorme (ancien faux positif) ;
- `anon` au-dessus du seuil pendant 2 controles consecutifs declenche (restart ou alerte
  selon le mode de l'unite) ;
- `anon` qui redescend remet le compteur a zero.

Tout passe par ``GUARD_ANON_FAKE`` / ``GUARD_FILE_FAKE`` / ``GUARD_HIGH_FAKE`` (valeurs
injectees) et ``GUARD_STATE`` (dossier d'etat temporaire) : le cgroup reel n'est jamais lu,
aucune unite systemd n'est touchee.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "wroom" / "hermes-mem-guard.sh"

UNIT = "hermes-dashboard.service"
GW = "hermes-gateway.service"
HIGH_DASHBOARD = 1887436800  # MemoryHigh dashboard : 1.76 GiB (mesure 07/12/2026)
HIGH_GW = 1048576000        # MemoryHigh gateway : 1000 MiB


def _run(args, *, state, anon="", gfile="", high="", units=UNIT):
    """Run the guard against injected values ; the real cgroup is never read."""
    env = dict(os.environ)
    env["GUARD_STATE"] = str(state)
    env["GUARD_HIGH_FAKE"] = high
    env["GUARD_ANON_FAKE"] = anon
    env["GUARD_FILE_FAKE"] = gfile
    env["GUARD_UNITS"] = units
    return subprocess.run(
        ["bash", str(SCRIPT), *(args or [])],
        capture_output=True, text=True, timeout=30, env=env, check=False,
    )


def _streak(state, unit=UNIT):
    f = Path(state) / f"{unit}.streak"
    return int(f.read_text().strip()) if f.exists() else 0


def test_script_exists_and_parses():
    assert SCRIPT.is_file(), f"garde introuvable : {SCRIPT}"
    check = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, check=False)
    assert check.returncode == 0, check.stderr


def test_anon_below_limit_does_not_fire_even_with_huge_file(tmp_path):
    """L'ancien faux positif : `file` enorme pousse `memory.current` haut, `anon` bas."""
    r = _run(
        ["--dry-run"], state=tmp_path,
        high=f"{UNIT}={HIGH_DASHBOARD}",
        anon=f"{UNIT}=185905152",          # ~177 MB, 9 % du MemoryHigh
        gfile=f"{UNIT}=1600000000",        # ~1.5 GB de page cache
    )
    assert r.returncode == 0, r.stderr
    assert "DECISION: not" in r.stdout, r.stdout
    assert "restart" not in r.stdout
    assert _streak(tmp_path) == 0


def test_anon_above_limit_twice_fires_restart(tmp_path):
    """Deux controles consecutifs au-dessus du seuil sur une unite `restart`."""
    high = f"{UNIT}={HIGH_DASHBOARD}"
    anon = f"{UNIT}=1800000000"  # ~95 % du MemoryHigh
    first = _run(["--dry-run"], state=tmp_path, high=high, anon=anon)
    assert "constat 1/2" in first.stdout, first.stdout
    assert "DECISION: restart" not in first.stdout
    second = _run(["--dry-run"], state=tmp_path, high=high, anon=anon)
    assert "constat 2/2" in second.stdout, second.stdout
    assert "DECISION: restart" in second.stdout, second.stdout


def test_anon_above_limit_twice_alert_mode_does_not_restart(tmp_path):
    """Meme seuil mais mode `alert` : alerte, jamais un restart sans GO."""
    high = f"{GW}={HIGH_GW}"
    anon = f"{GW}=960000000"  # ~91 %
    _run(["--dry-run"], state=tmp_path, high=high, anon=anon, units=f"{GW}:alert")
    r = _run(["--dry-run"], state=tmp_path, high=high, anon=anon, units=f"{GW}:alert")
    assert "ALERTE" in r.stdout, r.stdout
    assert "DECISION: restart" not in r.stdout
    assert "restart (non execute)" not in r.stdout


def test_anon_dropping_back_resets_the_streak(tmp_path):
    high = f"{UNIT}={HIGH_DASHBOARD}"
    _run(["--dry-run"], state=tmp_path, high=high, anon=f"{UNIT}=1800000000")  # 1/2
    r = _run(["--dry-run"], state=tmp_path, high=high, anon=f"{UNIT}=500000000")  # ~26 %
    assert "DECISION: not" in r.stdout, r.stdout
    assert _streak(tmp_path) == 0


def test_real_false_positive_of_20260712_is_now_not(tmp_path):
    """Le cas mesure : gateway a 909 Mo `current` pour 216 Mo `anon` -> not."""
    r = _run(
        ["--dry-run"], state=tmp_path, units=f"{GW}:alert",
        high=f"{GW}={HIGH_GW}",
        anon=f"{GW}=226492416",            # ~216 MB
        gfile=f"{GW}=526045184",           # ~501 MB de page cache
    )
    assert r.returncode == 0, r.stderr
    assert "DECISION: not" in r.stdout, r.stdout
    assert "ALERTE" not in r.stdout


def test_unknown_argument_is_refused(tmp_path):
    r = _run(["--nope"], state=tmp_path, high=f"{UNIT}={HIGH_DASHBOARD}",
             anon=f"{UNIT}=1")
    assert r.returncode == 2


def test_unwritable_state_dir_signals_instead_of_crashing(tmp_path):
    """Dossier d'etat non inscriptible : pas de crash, signal clair, decision rendue.

    Contrat : quand l'ecriture du streak echoue, l'echec n'est PLUS masque
    (``2>/dev/null``) — il sort en ``WARN`` sur stderr et le garde rend quand
    meme sa decision. Sinon un streak fige a l'ancienne valeur fait redemarrer
    sur un constat perime, et ``--dry-run`` renvoie un mur de ``Permission denied``
    au lieu de la preuve demandee.

    Reproduire l'echec : la ligne ``if ( : > "$path" ) 2>/dev/null`` de
    ``write_streak`` est remplacee dans une copie du script par un test
    inconditionnellement faux. Aucune unite systemd n'est touchee ; le seul
    comportement retire est la reussite possible de l'ecriture.
    """
    script = tmp_path / "guard-broken-fs.sh"
    body = SCRIPT.read_text()
    marker = '  if ( : > "$path" ) 2>/dev/null; then'
    assert marker in body, "marqueur write_streak introuvable dans le garde"
    script.write_text(body.replace(marker, '  if false; then'))
    os.chmod(script, 0o755)
    check = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert check.returncode == 0, check.stderr

    state = tmp_path / "state"
    state.mkdir()
    env = dict(os.environ)
    env.update({
        "GUARD_STATE": str(state),
        "GUARD_HIGH_FAKE": f"{UNIT}={HIGH_DASHBOARD}",
        "GUARD_ANON_FAKE": f"{UNIT}=1800000000",   # 95 % : seuil depasse
        "GUARD_UNITS": UNIT,
    })
    r = subprocess.run(
        ["bash", str(script), "--dry-run"], capture_output=True, text=True,
        timeout=30, env=env, check=False,
    )
    assert r.returncode == 0, r.stderr
    assert "constat 1/2" in r.stdout, r.stdout
    assert "WARN" in r.stderr and "impossible d'ecrire" in r.stderr, r.stderr
    assert "Permission denied" not in r.stdout, r.stdout
