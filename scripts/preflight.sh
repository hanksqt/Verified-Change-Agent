#!/usr/bin/env bash
# Phase 0 preflight (PROJECT_SPEC.md Section 5). Read-only: it never installs,
# fixes or deletes anything. One PASS, WARN or FAIL line per item; exit 1 on any FAIL.
set -u

repo=$(cd "$(dirname "$0")/.." && pwd)
fails=0

report() { # status item detail
  printf '%-4s  %-14s %s\n' "$1" "$2" "$3"
  if [ "$1" = FAIL ]; then fails=$((fails + 1)); fi
}

docker_ok=false
if docker info >/dev/null 2>&1; then docker_ok=true; fi

# 1. Other lab
if ! $docker_ok; then
  report FAIL "Other lab" "docker daemon not reachable, cannot check"
else
  agw=$(docker ps -q --filter label=containerlab=agw)
  if [ -z "$agw" ]; then
    report PASS "Other lab" "no running container with label containerlab=agw"
  else
    report FAIL "Other lab" "$(echo "$agw" | wc -l) agw container(s) running; destroy that lab from its own repo"
  fi
fi

# 2. SSSE3
if grep -qw ssse3 /proc/cpuinfo; then
  report PASS "SSSE3" "present in /proc/cpuinfo"
else
  report FAIL "SSSE3" "missing from /proc/cpuinfo; SR Linux will not deploy"
fi

# 3. Memory (MemAvailable, in kB). Memory the running vca lab already uses counts as available,
# so the check gives the same answer with the lab up (docker stats shows 0B for SR Linux nodes).
avail_kb=$(awk '$1 == "MemAvailable:" {print $2}' /proc/meminfo)
lab_kb=0
if $docker_ok; then
  for pid in $(docker ps -q --filter label=containerlab=vca | xargs -r docker inspect -f '{{.State.Pid}}'); do
    cg=$(awk -F: '$1 == "0" {print $3}' "/proc/$pid/cgroup" 2>/dev/null)
    f="/sys/fs/cgroup$cg/memory.current"
    if [ -n "$cg" ] && [ -r "$f" ]; then lab_kb=$((lab_kb + $(<"$f") / 1024)); fi
  done
fi
if [ -z "$avail_kb" ]; then
  report FAIL "Memory" "MemAvailable not found in /proc/meminfo"
else
  avail_kb=$((avail_kb + lab_kb))
  avail_gib=$(awk -v kb="$avail_kb" 'BEGIN {printf "%.1f", kb / 1048576}')
  note=""
  if [ "$lab_kb" -gt 0 ]; then
    note=" (includes $(awk -v kb="$lab_kb" 'BEGIN {printf "%.1f", kb / 1048576}') GiB in use by the vca lab)"
  fi
  if [ "$avail_kb" -ge $((10 * 1048576)) ]; then
    report PASS "Memory" "${avail_gib} GiB available${note}"
  elif [ "$avail_kb" -ge $((6 * 1048576)) ]; then
    report WARN "Memory" "${avail_gib} GiB available (6 to 10 GiB): use the mini profile${note}"
  else
    report FAIL "Memory" "${avail_gib} GiB available, below 6 GiB${note}"
  fi
fi

# 4. Containerlab
if command -v containerlab >/dev/null 2>&1; then
  v=$(containerlab version 2>/dev/null | awk '$1 == "version:" {print $2; exit}')
  if [ "$v" = 0.83.0 ]; then
    report PASS "Containerlab" "0.83.0"
  else
    report FAIL "Containerlab" "found '${v:-unknown}', need 0.83.0"
  fi
else
  report FAIL "Containerlab" "not installed, need 0.83.0"
fi

# 5. gnmic
if command -v gnmic >/dev/null 2>&1; then
  v=$(gnmic version 2>/dev/null | awk '$1 == "version" {print $3; exit}')
  if [ "$v" = 0.50.0 ]; then
    report PASS "gnmic" "0.50.0"
  else
    report FAIL "gnmic" "found '${v:-unknown}', need 0.50.0"
  fi
else
  report FAIL "gnmic" "not installed, need 0.50.0"
fi

# 6. Images
images="ghcr.io/nokia/srlinux:26.7.2 quay.io/frrouting/frr:containerlab-10.7.1 ghcr.io/srl-labs/network-multitool:v0.10.0"
if ! $docker_ok; then
  report FAIL "Images" "docker daemon not reachable, cannot check"
else
  missing=""
  for img in $images; do
    docker image inspect "$img" >/dev/null 2>&1 || missing="$missing $img"
  done
  if [ -z "$missing" ]; then
    report PASS "Images" "all three present locally"
  else
    report FAIL "Images" "missing:$missing"
  fi
fi

# 7. Subnet: 172.20.30.0/24 must not overlap any route or Docker network
# shellcheck disable=SC2086 # split the address on dots on purpose
ip2int() { local IFS=.; set -- $1; echo $(( ($1 << 24) + ($2 << 16) + ($3 << 8) + $4 )); }
overlaps() { # cidr: true if it overlaps 172.20.30.0/24
  local ip=${1%/*} len=32 start end
  case $1 in */*) len=${1#*/} ;; esac
  start=$(( $(ip2int "$ip") & ((0xFFFFFFFF << (32 - len)) & 0xFFFFFFFF) ))
  end=$(( start + (1 << (32 - len)) - 1 ))
  [ "$start" -le "$t_end" ] && [ "$t_start" -le "$end" ]
}
t_start=$(ip2int 172.20.30.0)
t_end=$((t_start + 255))
ipv4='^[0-9]+[.][0-9]+[.][0-9]+[.][0-9]+(/[0-9]+)?$'

clashes=""
own=false # this lab's own vca-mgmt network is not a clash
for cidr in $(ip -4 route | awk -v re="$ipv4" '{for (i = 1; i <= 2; i++) if ($i ~ re) {print $i; break}}'); do
  overlaps "$cidr" && clashes="$clashes route:$cidr"
done
if $docker_ok; then
  # shellcheck disable=SC2046 # one argument per network id on purpose
  while read -r name subnets; do
    for cidr in $subnets; do
      [[ $cidr =~ $ipv4 ]] || continue
      if overlaps "$cidr"; then
        if [ "$name" = vca-mgmt ] && [ "$cidr" = 172.20.30.0/24 ]; then own=true; else clashes="$clashes docker:$name=$cidr"; fi
      fi
    done
  done < <(docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}')
fi
if $own; then # drop the route that the vca-mgmt bridge itself adds
  clashes=${clashes/ route:172.20.30.0\/24/}
fi
if ! $docker_ok; then
  report FAIL "Subnet" "docker daemon not reachable, cannot check Docker networks"
elif [ -n "$clashes" ]; then
  report FAIL "Subnet" "172.20.30.0/24 overlaps:$clashes"
elif $own; then
  report PASS "Subnet" "172.20.30.0/24 used only by this lab's vca-mgmt network"
else
  report PASS "Subnet" "172.20.30.0/24 free"
fi

# 8. uv and Python
if command -v uv >/dev/null 2>&1; then
  uv_v=$(uv --version 2>/dev/null | awk '{print $2}')
  py=$(uv python find 3.14 2>/dev/null)
  if [ "$uv_v" = 0.13.15 ] && [ -n "$py" ]; then
    report PASS "uv and Python" "uv 0.13.15, Python 3.14 at $py"
  else
    report FAIL "uv and Python" "uv '${uv_v:-unknown}' (need 0.13.15), Python 3.14 ${py:+found}${py:-not found}"
  fi
else
  report FAIL "uv and Python" "uv not installed, need 0.13.15"
fi

# 9. Skills: Claude Code loads them from ~/.claude/skills and from synced plugins,
# so a skill counts if its SKILL.md is in either place (.trash and cache are not loaded).
skills="spec-to-tickets executing-plans test-first prove-it-works diff-review ponytail bug-hunt code-architecture app-security-review security-scan session-handoff humanizer"
missing=""
for s in $skills; do
  found=$(find -L "$HOME/.claude/skills" "$HOME/.claude/plugins/synced" -path "*/skills/$s/SKILL.md" -print -quit 2>/dev/null)
  [ -n "$found" ] || missing="$missing $s"
done
if [ -z "$missing" ]; then
  report PASS "Skills" "all 12 listed skills installed"
else
  report WARN "Skills" "missing:$missing"
fi

# 10. Git hygiene
if git -C "$repo" check-ignore -q CLAUDE.md && git -C "$repo" check-ignore -q .secrets/x; then
  report PASS "Git hygiene" "CLAUDE.md and .secrets/ are ignored"
else
  report FAIL "Git hygiene" "CLAUDE.md or .secrets/ is not ignored (or CLAUDE.md is tracked)"
fi

[ "$fails" -eq 0 ] || exit 1
