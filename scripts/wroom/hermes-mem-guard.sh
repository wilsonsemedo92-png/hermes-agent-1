#!/bin/bash
# Garde memoire des services Hermes.
#
# Mesure JUSTE : on compare la memoire ANONYME du cgroup (`memory.stat: anon`,
# c.-a-d. les pages reellement possedees par les processus) au plafond, jamais
# `memory.current`. `memory.current` inclut le page cache (`file`) et le slab
# (`kernel`) : un service qui a simplement LU de gros fichiers gonfle
# `memory.current` sans fuite reelle, et un redemarrage pour ce cache coupe les
# sessions en cours pour rien.
#
# Mesure 07/12/2026 : dashboard `current` 261 Mo = anon 186 Mo + file 74 Mo ;
# gateway `current` 909 Mo = anon 216 Mo + file 526 Mo + kernel 159 Mo. Le gros
# de l'ecart est du page cache recuperable (memory.reclaim -300 Mo sans tuer un
# process), pas une fuite de processus.
#
# MemoryHigh d'un cgroup plafonne `memory.current`, donc il inclut le cache :
# le garde vise un seuil sur `anon` exprime en % du MemoryHigh (ANON_LIMIT).
# On ne redemarre pas pour du cache : seulement quand la memoire de PROCESSUS
# tenue sur 2 controles depasse ce seuil.
#
#   restart -> systemctl restart (unites deja autorisees par GO Wilson)
#   alert   -> journal + fichier d'alerte (aucun restart sans GO nominatif)
#
# Modes :
#   (defaut)      agir
#   --dry-run     afficher la decision (restart/not) sans rien redemarrer.
#   --stat-only   afficher current/anon/file/kernel/slab par unite et sortir.
#
# Variables surchargeables (tests / mesure) :
#   GUARD_STATE      dossier d'etat (defaut /var/lib/hermes-mem-guard)
#   GUARD_UNITS      liste "unite:mode" (remplace UNITS)
#   GUARD_CG_ROOT    racine cgroup (defaut /sys/fs/cgroup/system.slice)
#   GUARD_ANON_FAKE  "unit=bytes" par ligne : remplace la lecture anon
#   GUARD_HIGH_FAKE  "unit=bytes" par ligne : remplace le MemoryHigh
#   GUARD_FILE_FAKE  "unit=bytes" par ligne : remplace la lecture file
set -uo pipefail

DRY_RUN=0
STAT_ONLY=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY_RUN=1;;
    --stat-only) STAT_ONLY=1;;
    -h|--help) sed -n '2,45p' "$0"; exit 0;;
    *) echo "argument inconnu: $a" >&2; exit 2;;
  esac
done

# Seuil sur `anon` seul, en % du MemoryHigh. Defaut 85 % : si la vraie memoire
# de processus approche le plafond cgroup, on agit ; du page cache qui pousse
# `memory.current` haut ne declenche plus.
ANON_LIMIT=${ANON_LIMIT:-85}
TAG=hermes-mem-guard

if [ -n "${GUARD_STATE:-}" ]; then
  STATE="$GUARD_STATE"
  mkdir -p "$STATE" 2>/dev/null || { echo "dossier d'etat $STATE inaccessible" >&2; exit 1; }
else
  STATE=/var/lib/hermes-mem-guard
  if ! mkdir -p "$STATE" 2>/dev/null || ! ( : > "$STATE/.writetest" ) 2>/dev/null; then
    # Repli explicite et BRUYANT : hors root, /var/lib/hermes-mem-guard n'est
    # pas inscriptible. On bascule sur un dossier utilisateur pour que
    # --dry-run reste utilisable (c'est la preuve demandee par la carte).
    STATE="${XDG_RUNTIME_DIR:-/tmp}/hermes-mem-guard-$(id -u)"
    mkdir -p "$STATE" 2>/dev/null || true
    echo "WARN $TAG: /var/lib/hermes-mem-guard non inscriptible (utilisateur $(id -un)) -> etat dans $STATE" >&2
  fi
  rm -f "$STATE/.writetest" 2>/dev/null
fi

CG_ROOT=${GUARD_CG_ROOT:-/sys/fs/cgroup/system.slice}

# "unite:mode"
UNITS=${GUARD_UNITS:-"
hermes-dashboard.service:restart
hermes-gateway.service:alert
hermes-gateway-finance.service:alert
hermes-gateway-tech.service:alert
hermes-gateway-jean.service:alert
hermes-gateway-juridique.service:alert
hermes-gateway-nooraa.service:alert
"}

# lit un champ "nom valeur" de memory.stat (0 si absent)
stat_field() {
  local file="$1" key="$2" v
  v=$(awk -v k="$key" '$1==k {print $2; found=1} END{if(!found) print 0}' "$file" 2>/dev/null)
  printf '%s' "${v:-0}"
}

# cherche "unit=VALUE" dans un blob multi-lignes ; exit 1 si absent
fake_lookup() {
  local blob="$1" unit="$2" v
  [ -n "$blob" ] || return 1
  v=$(printf '%s\n' "$blob" | awk -F= -v u="$unit" '$1==u {print $2; found=1} END{exit found?0:1}')
  printf '%s' "$v"
}

mb() { echo $(( $1 / 1048576 )); }

# Ecrit un compteur de streak et NE MASQUE JAMAIS l'echec : si l'ecriture echoue
# (dossier d'etat non inscriptible hors root, FS plein...), on le signale sur
# stderr + logger. Sans ce signal, un streak fige a l'ancienne valeur ferait
# redemarrer sur un compteur perime (faux positif) sans que personne ne le voie.
write_streak() {
  local path="$1" value="$2" msg
  if ( : > "$path" ) 2>/dev/null; then
    if printf '%s\n' "$value" > "$path" 2>/dev/null; then
      return 0
    fi
  fi
  msg="impossible d'ecrire $path (streak=${value}) : compteur non persiste"
  printf 'WARN %s: %s\n' "$TAG" "$msg" >&2
  logger -t "$TAG" "WARN $msg" 2>/dev/null || true
  return 1
}

for item in $UNITS; do
  # le shell coupe les espaces, pas les instructions : on retire les blancs
  # autour de l'element pour tolerer "unit:restart unit2:alert" inline.
  item=$(printf '%s' "$item" | tr -d '[:space:]')
  [ -n "$item" ] || continue
  # Une entree sans ":" est une unite seule : mode par defaut "restart" (le
  # seul mode qui agit, et il etait deja autorise par GO pour le dashboard).
  # C'est ce que produit "GUARD_UNITS=hermes-dashboard.service" en test.
  U=${item%%:*}; MODE=${item#*:}
  [ "$U" = "$MODE" ] && MODE=restart
  [ -n "$U" ] || continue

  HIGH=""
  if ! { [ -n "${GUARD_HIGH_FAKE:-}" ] && HIGH=$(fake_lookup "$GUARD_HIGH_FAKE" "$U"); }; then
    HIGH=$(systemctl show -p MemoryHigh --value "$U" 2>/dev/null)
  fi
  case "$HIGH" in ''|infinity|0|infinity*|*[!0-9]*) continue;; esac

  CUR=0; ANON=0; FILE=0; KERNEL=0; SLAB=0; FAKED_ANON=0
  if [ -n "${GUARD_ANON_FAKE:-}" ] && ANON=$(fake_lookup "$GUARD_ANON_FAKE" "$U"); then
    FAKED_ANON=1
    FILE=$(fake_lookup "${GUARD_FILE_FAKE:-}" "$U" 2>/dev/null || echo 0)
    CUR=$(( ANON + FILE ))
  else
    CG="$CG_ROOT/$U"
    [ -d "$CG" ] || { [ "$DRY_RUN" -eq 1 ] && echo "$U (cgroup absent) -> skip"; continue; }
    if ! systemctl is-active --quiet "$U" 2>/dev/null; then
      [ "$DRY_RUN" -eq 1 ] && echo "$U inactif -> not"
      write_streak "$STATE/$U.streak" 0 || true
      continue
    fi
    CUR=$(cat "$CG/memory.current" 2>/dev/null || echo 0)
    ANON=$(stat_field "$CG/memory.stat" anon)
    FILE=$(stat_field "$CG/memory.stat" file)
    KERNEL=$(stat_field "$CG/memory.stat" kernel)
    SLAB=$(stat_field "$CG/memory.stat" slab)
  fi

  PCT=$(( ANON * 100 / HIGH ))
  STREAK="$STATE/$U.streak"

  if [ "$STAT_ONLY" -eq 1 ]; then
    printf '%s cur=%sMB anon=%sMB file=%sMB kernel=%sMB slab=%sMB anon_pct=%s%%\n' \
      "$U" "$(mb "$CUR")" "$(mb "$ANON")" "$(mb "$FILE")" "$(mb "$KERNEL")" "$(mb "$SLAB")" "$PCT"
    continue
  fi

  if [ "$PCT" -ge "$ANON_LIMIT" ]; then
    # En --dry-run le streak est PERSISTE pour permettre de simuler la 2e
    # passe consecutives sans toucher au dossier reel (les tests le passent
    # un GUARD_STATE temporaire).
    N=$(( $(cat "$STREAK" 2>/dev/null || echo 0) + 1 ))
    write_streak "$STREAK" "$N" || true
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "DRY-RUN $U anon ${PCT}% du plafond (${ANON}o / ${HIGH}o) cur=$(mb "$CUR")MB file=$(mb "$FILE")MB constat ${N}/2 (mode $MODE)"
    else
      logger -t "$TAG" "$U anon ${PCT}% du plafond ($(mb "$ANON")/$(mb "$HIGH") MB ; cur=$(mb "$CUR")MB file=$(mb "$FILE")MB) — constat ${N}/2 (mode $MODE)"
    fi
    if [ "$N" -ge 2 ]; then
      if [ "$MODE" = restart ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
          echo "DRY-RUN $U seuil anon tenu (${N}/2) -> DECISION: restart (non execute)"
        else
          logger -t "$TAG" "$U seuil anon tenu : redemarrage preventif"
          systemctl restart "$U"; write_streak "$STREAK" 0 || true
        fi
      else
        if [ "$DRY_RUN" -eq 1 ]; then
          echo "DRY-RUN $U ALERTE: anon ${PCT}% du plafond (non ecrite)"
        else
          printf '%s %s anon %s%% %s/%s MB\n' "$(date -Iseconds)" "$U" "$PCT" "$(mb "$ANON")" "$(mb "$HIGH")" >> "$STATE/alertes.txt" 2>/dev/null || true
          logger -t "$TAG" "$U ALERTE anon : ${PCT}% du plafond, restart non autorise sans GO nominatif de Wilson"
        fi
      fi
    elif [ "$DRY_RUN" -eq 1 ]; then
      echo "DRY-RUN $U ${N}/2 -> not encore"
    fi
  else
    # Le streak remis a zero en dry-run aussi : le dossier d'etat des tests est
    # temporaire, et sans ca une 2e passe simulee verrait encore le constat 1/2.
    write_streak "$STATE/$U.streak" 0 || true
    [ "$DRY_RUN" -eq 1 ] && echo "DRY-RUN $U anon ${PCT}% (${ANON}o / ${HIGH}o) cur=$(mb "$CUR")MB file=$(mb "$FILE")MB -> DECISION: not"
  fi
done
exit 0
