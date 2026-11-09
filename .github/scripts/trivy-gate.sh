#!/usr/bin/env bash
# C6 이미지 스캔 게이트. CI(.github/workflows/ci.yml)의 image·publish job이 같은 순서로 부른다.
#
#   trivy-gate.sh check-ignore <예외 파일>   예외 항목 형식 확인(id·statement·expired_at 필수, 기한 제한)
#   trivy-gate.sh summary <Trivy JSON>       등급별 개수와 CRITICAL·HIGH 목록을 Markdown으로 출력
#   trivy-gate.sh gate <Trivy JSON>          차단 기준을 넘는 취약점이 있으면 실패(exit 1)
#
# 차단 기준은 환경 변수로 받는다. 값은 ci.yml 맨 위 env에 있다.
#   SCAN_GATE_SEVERITIES   차단 등급(쉼표 구분). 예: CRITICAL
#   SCAN_GATE_FIXED_ONLY   true면 고친 버전이 있는 취약점만 차단한다(고친 버전이 없으면 보고만).
#   SCAN_IGNORE_MAX_DAYS   예외 만료일은 오늘부터 이 일수 안이어야 한다.
set -euo pipefail

SCAN_GATE_SEVERITIES="${SCAN_GATE_SEVERITIES:-CRITICAL}"
SCAN_GATE_FIXED_ONLY="${SCAN_GATE_FIXED_ONLY:-true}"
SCAN_IGNORE_MAX_DAYS="${SCAN_IGNORE_MAX_DAYS:-30}"

# 차단 대상 목록. 한 줄에 하나: 등급<TAB>ID<TAB>패키지<TAB>설치 버전<TAB>고친 버전
blocked_rows() {
  jq -r --arg sev "$SCAN_GATE_SEVERITIES" --arg fixed_only "$SCAN_GATE_FIXED_ONLY" '
    ($sev | split(",")) as $sevs
    | [ .Results[]? | .Vulnerabilities[]?
        | select(.Severity as $s | $sevs | index($s))
        | select($fixed_only != "true" or ((.FixedVersion // "") != ""))
        | [.Severity, .VulnerabilityID, .PkgName, .InstalledVersion, (.FixedVersion // "-")] ]
    | unique | .[] | @tsv' "$1"
}

check_ignore() {
  local file="$1"
  if [ ! -f "$file" ]; then
    echo "::error::예외 파일이 없습니다: $file"
    return 1
  fi
  local today max
  today="$(date -u +%F)"
  max="$(date -u -d "+${SCAN_IGNORE_MAX_DAYS} days" +%F 2>/dev/null || date -u -v+"${SCAN_IGNORE_MAX_DAYS}"d +%F)"
  local problems
  problems="$(yq -o=json '.' "$file" | jq -r --arg today "$today" --arg max "$max" '
    (. // {}) as $doc
    | ( [ $doc | keys[] | select(. != "vulnerabilities") | "허용하지 않는 항목 종류: \(.) (vulnerabilities만 쓴다)" ]
      + [ ($doc.vulnerabilities // [])[]
          | (.id // "") as $id
          | ((.expired_at // "") | tostring | .[0:10]) as $exp
          | if $id == "" then "id가 없는 항목이 있다"
            elif ((.statement // "") | tostring | length) < 10 then "\($id): statement(사유)를 10자 이상 적는다"
            elif ($exp | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$") | not) then "\($id): expired_at(YYYY-MM-DD)이 없다"
            elif $exp < $today then "\($id): 만료됨(\($exp)). 고치거나 사유를 다시 확인해 기한을 새로 정한다"
            elif $exp > $max then "\($id): 만료일 \($exp)이 너무 멀다(최대 \($max))"
            else empty end ] )
    | .[]')"
  if [ -n "$problems" ]; then
    while IFS= read -r line; do echo "::error file=${file}::${line}"; done <<< "$problems"
    return 1
  fi
  local count
  count="$(yq '(.vulnerabilities // []) | length' "$file")"
  echo "예외 파일 확인: ${count}건, 모두 사유·만료일 있음(만료일 상한 ${max})"
}

summary() {
  local report="$1" image="${2:-}"
  local blocked
  blocked="$(blocked_rows "$report")"
  echo "### Trivy 이미지 스캔"
  echo
  [ -n "$image" ] && echo "- 이미지: \`$image\`"
  echo "- OS: $(jq -r '(.Metadata.OS.Family // "?") + " " + (.Metadata.OS.Name // "?")' "$report")"
  echo "- 차단 기준: ${SCAN_GATE_SEVERITIES}$([ "$SCAN_GATE_FIXED_ONLY" = true ] && echo " 중 고친 버전이 있는 것")"
  if [ -z "$blocked" ]; then
    echo "- 결과: **통과**"
  else
    echo "- 결과: **실패** — 차단 대상 $(wc -l <<< "$blocked" | tr -d ' ')건"
  fi
  echo
  echo "| 등급 | 전체 | 고친 버전 있음 |"
  echo "|---|---:|---:|"
  jq -r '
    [ .Results[]? | .Vulnerabilities[]? ] as $v
    | ["CRITICAL","HIGH","MEDIUM","LOW","UNKNOWN"][] as $s
    | ($v | map(select(.Severity == $s))) as $m
    | "| \($s) | \($m | length) | \($m | map(select((.FixedVersion // "") != "")) | length) |"' "$report"
  echo
  local rows
  rows="$(jq -r '
    [ .Results[]? | .Vulnerabilities[]? | select(.Severity == "CRITICAL" or .Severity == "HIGH")
      | [.Severity, .VulnerabilityID, .PkgName, .InstalledVersion, (.FixedVersion // "-"), (.Status // "-")] ]
    | unique | sort_by(.[0], .[1]) | .[] | "| " + join(" | ") + " |"' "$report")"
  if [ -n "$rows" ]; then
    local n
    n="$(wc -l <<< "$rows" | tr -d ' ')"
    echo "<details><summary>CRITICAL·HIGH ${n}건</summary>"
    echo
    echo "| 등급 | ID | 패키지 | 설치 버전 | 고친 버전 | 상태 |"
    echo "|---|---|---|---|---|---|"
    head -n 100 <<< "$rows"
    [ "$n" -gt 100 ] && echo && echo "(100건까지만 표시. 전체는 trivy-report artifact)"
    echo
    echo "</details>"
  fi
}

gate() {
  local report="$1"
  local blocked
  blocked="$(blocked_rows "$report")"
  if [ -z "$blocked" ]; then
    echo "차단 기준(${SCAN_GATE_SEVERITIES}, 고친 버전 있는 것만=${SCAN_GATE_FIXED_ONLY})을 넘는 취약점 없음"
    return 0
  fi
  while IFS=$'\t' read -r sev id pkg installed fixed; do
    echo "::error title=Trivy ${sev}::${id} ${pkg} ${installed} -> ${fixed}"
  done <<< "$blocked"
  echo "차단 대상 $(wc -l <<< "$blocked" | tr -d ' ')건. 버전을 올리거나, 올릴 수 없으면 .github/trivyignore.yaml 예외 규칙을 따른다."
  return 1
}

cmd="${1:-}"
shift || true
case "$cmd" in
  check-ignore) check_ignore "$@" ;;
  summary) summary "$@" ;;
  gate) gate "$@" ;;
  *) echo "usage: $0 {check-ignore <file>|summary <report.json> [image]|gate <report.json>}" >&2; exit 2 ;;
esac
