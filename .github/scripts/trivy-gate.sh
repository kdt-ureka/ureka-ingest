#!/usr/bin/env bash
# C6 이미지 스캔 게이트. CI(.github/workflows/ci.yml)의 image job이 부른다.
#
#   trivy-gate.sh check-ignore <예외 파일>
#       예외 파일 형식 확인. 단일 YAML 문서, 최상위 vulnerabilities 배열만, 항목 키는
#       id·statement·expired_at·purls·paths만 허용. 위반하면 실패(exit 1).
#   trivy-gate.sh verify-report <Trivy JSON> <이미지 이름> <이미지 ID>
#       보고서가 그 이미지를 실제로 스캔한 Trivy 이미지 보고서인지 확인. 아니면 실패.
#   trivy-gate.sh summary <Trivy JSON> <이미지 이름> <이미지 ID>
#       verify-report 후 등급별 개수와 CRITICAL·HIGH 목록을 Markdown으로 출력.
#   trivy-gate.sh gate <Trivy JSON> <이미지 이름> <이미지 ID>
#       verify-report 후 차단 기준을 넘는 취약점이 있으면 실패.
#
# 차단 기준은 환경 변수로 받는다. 값은 ci.yml 맨 위 env에 있다.
#   SCAN_GATE_SEVERITIES   차단 등급(쉼표 구분). 예: CRITICAL
#   SCAN_GATE_FIXED_ONLY   true면 고친 버전이 있는 취약점만 차단한다(고친 버전이 없으면 보고만).
#   SCAN_IGNORE_MAX_DAYS   예외 만료일은 내일부터 오늘+이 일수 사이여야 한다.
#   SCAN_TODAY             (시험용) 기준일 YYYY-MM-DD. 비우면 오늘(UTC).
set -euo pipefail

SCAN_GATE_SEVERITIES="${SCAN_GATE_SEVERITIES:-CRITICAL}"
SCAN_GATE_FIXED_ONLY="${SCAN_GATE_FIXED_ONLY:-true}"
SCAN_IGNORE_MAX_DAYS="${SCAN_IGNORE_MAX_DAYS:-30}"

die() { echo "::error::$*"; exit 1; }

# 날짜 계산은 jq로 한다(GNU·BSD date 차이를 피한다). 입력·출력은 UTC 기준 YYYY-MM-DD.
today_utc() {
  if [ -n "${SCAN_TODAY:-}" ]; then echo "$SCAN_TODAY"; else jq -nr 'now | strftime("%Y-%m-%d")'; fi
}
add_days() { jq -nr --arg d "$1" --argjson n "$2" '($d + "T00:00:00Z" | fromdateiso8601) + $n * 86400 | strftime("%Y-%m-%d")'; }

check_ignore() {
  local file="$1"
  [ -f "$file" ] || die "예외 파일이 없습니다: $file"
  command -v yq >/dev/null || die "yq가 없습니다"

  # 단일 YAML 문서만 허용한다. 두 번째 문서(---)는 Trivy가 무시해 검토와 실제 적용이 달라질 수 있다.
  local docs
  docs="$(yq eval-all '[document_index] | unique | length' "$file")" || die "${file}: YAML을 읽지 못했습니다"
  [ "$docs" = 1 ] || die "${file}: YAML 문서는 하나여야 합니다(현재 ${docs}개)"

  local today min max
  today="$(today_utc)"
  min="$(add_days "$today" 1)"
  max="$(add_days "$today" "$SCAN_IGNORE_MAX_DAYS")"

  local problems
  # Trivy는 따옴표 없는 YAML 날짜(!!timestamp)만 읽는다. 따옴표로 감싸면 스캔이 실패하므로 여기서 먼저 잡는다.
  local tags
  tags="$(yq -o=json '[ (.vulnerabilities // [] | select(tag == "!!seq") | .[]) | (.expired_at | tag) ]' "$file" 2>/dev/null || echo '[]')"

  local problems
  problems="$(yq -o=json '.' "$file" | jq -r --arg min "$min" --arg max "$max" --argjson tags "$tags" '
    def is_date: type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
      and ((try (. + "T00:00:00Z" | fromdateiso8601 | strftime("%Y-%m-%d")) catch "") == .);
    def strlist: type == "array" and length > 0 and all(.[]; type == "string" and length > 0 and (test("\\s") | not));
    if type != "object" then ["최상위는 vulnerabilities 하나만 있는 매핑이어야 한다"]
    else
      [ keys[] | select(. != "vulnerabilities") | "허용하지 않는 최상위 키: \(.) (vulnerabilities만 쓴다)" ]
      + ( if (has("vulnerabilities") | not) then ["vulnerabilities가 없다. 예외가 없으면 vulnerabilities: [] 로 적는다"]
          elif (.vulnerabilities | type) != "array" then ["vulnerabilities는 배열이어야 한다"]
          else
            (.vulnerabilities) as $v
            | [ $v | to_entries[]
                | (.key + 1) as $n | .value as $e
                | ( if ($e | type) != "object" then ["\($n)번 항목: 매핑이어야 한다"]
                    else
                      ( ($e.id // "") | tostring ) as $id
                      | [ $e | keys[] | select(IN("id","statement","expired_at","purls","paths") | not)
                          | "\($n)번 항목(\($id)): 허용하지 않는 키 \(.)" ]
                      + ( if ($e.id | type) != "string" or ($e.id | test("^(CVE-[0-9]{4}-[0-9]{4,}|GHSA(-[23456789cfghjmpqrvwx]{4}){3})$") | not)
                          then ["\($n)번 항목: id는 CVE-YYYY-NNNN 또는 GHSA-xxxx-xxxx-xxxx 형식이어야 한다(현재 \($e.id | tojson))"] else [] end )
                      + ( if ($e.statement | type) != "string" or ($e.statement | length) < 10
                          then ["\($n)번 항목(\($id)): statement(사유)는 10자 이상 문자열이어야 한다"] else [] end )
                      + ( if ($tags[$n - 1] // "") != "!!timestamp"
                          then ["\($n)번 항목(\($id)): expired_at은 따옴표 없이 YYYY-MM-DD로 적는다(Trivy가 날짜로 읽는 형식)"]
                          elif ($e.expired_at | is_date | not)
                          then ["\($n)번 항목(\($id)): expired_at은 실제 날짜 YYYY-MM-DD 문자열이어야 한다(현재 \($e.expired_at | tojson))"]
                          elif $e.expired_at < $min then ["\($n)번 항목(\($id)): 만료됨(\($e.expired_at)). Trivy는 만료일 0시(UTC)부터 예외를 적용하지 않는다"]
                          elif $e.expired_at > $max then ["\($n)번 항목(\($id)): 만료일 \($e.expired_at)이 너무 멀다(최대 \($max))"]
                          else [] end )
                      + ( if ($e | has("purls") or has("paths")) | not
                          then ["\($n)번 항목(\($id)): 범위를 purls(또는 paths)로 좁힌다. 이미지 전체 예외는 허용하지 않는다"] else [] end )
                      + ( if ($e | has("purls")) and (($e.purls | strlist | not)
                               or ($e.purls | all(.[]; test("^pkg:[a-z0-9.+-]+/[^@?#]+(@[^?#]+)?$")) | not))
                          then ["\($n)번 항목(\($id)): purls는 pkg:<type>/<name>[@<version>] 문자열 배열이어야 한다"] else [] end )
                      + ( if ($e | has("paths")) and (($e.paths | strlist | not)
                               or ($e.paths | any(.[]; startswith("/") or test("(^|/)\\.\\.(/|$)"))))
                          then ["\($n)번 항목(\($id)): paths는 / 로 시작하지 않고 .. 이 없는 상대 경로 문자열 배열이어야 한다"] else [] end )
                    end ) []
              ]
            + [ $v | map(select(type == "object") | .id) | group_by(.) | .[] | select(length > 1)
                | "같은 id가 \(length)번 있다: \(.[0]). 한 항목에 purls를 모아 적는다" ]
          end )
    end | .[]')" || die "${file}: 예외 파일을 검사하지 못했습니다"

  if [ -n "$problems" ]; then
    while IFS= read -r line; do echo "::error file=${file}::${line}"; done <<< "$problems"
    return 1
  fi
  echo "예외 파일 확인: $(yq '.vulnerabilities | length' "$file")건, 형식·사유·범위·만료일(${min}~${max}) 이상 없음"
}

verify_report() {
  local report="$1" image="$2" image_id="$3"
  [ -s "$report" ] || die "보고서가 없거나 비어 있습니다: $report"
  [ -n "$image" ] && [ -n "$image_id" ] || die "이미지 이름과 이미지 ID가 필요합니다"
  local problems
  problems="$(jq -r --arg image "$image" --arg id "$image_id" '
    if type != "object" then ["보고서가 JSON 객체가 아니다"]
    else
      [ if .SchemaVersion != 2 then "SchemaVersion이 2가 아니다(\(.SchemaVersion | tojson))" else empty end,
        if .ArtifactType != "container_image" then "ArtifactType이 container_image가 아니다(\(.ArtifactType | tojson))" else empty end,
        if .ArtifactName != $image then "스캔 대상이 다르다: \(.ArtifactName | tojson) (기대: \($image))" else empty end,
        if .Metadata.ImageID != $id then "이미지 ID가 다르다: \(.Metadata.ImageID | tojson) (기대: \($id))" else empty end,
        if (.Results | type) != "array" or (.Results | length) == 0 then "Results가 없다(패키지를 하나도 찾지 못한 보고서는 판정하지 않는다)" else empty end,
        if (.Results | type) == "array" and (.Results | any(.[]; (.Target | type) != "string" or ((.Vulnerabilities // []) | type) != "array"))
          then "Results 항목 형식이 다르다(Target·Vulnerabilities)" else empty end ]
    end | .[]' "$report" 2>/dev/null)" || die "보고서를 JSON으로 읽지 못했습니다: $report"
  if [ -n "$problems" ]; then
    while IFS= read -r line; do echo "::error title=Trivy report::${line}"; done <<< "$problems"
    return 1
  fi
}

# 차단 대상 목록. 한 줄에 하나: 등급<TAB>ID<TAB>패키지<TAB>설치 버전<TAB>고친 버전
blocked_rows() {
  jq -r --arg sev "$SCAN_GATE_SEVERITIES" --arg fixed_only "$SCAN_GATE_FIXED_ONLY" '
    ($sev | split(",")) as $sevs
    | [ .Results[] | (.Vulnerabilities // [])[]
        | select(.Severity as $s | $sevs | index($s))
        | select($fixed_only != "true" or ((.FixedVersion // "") != ""))
        | [.Severity, .VulnerabilityID, .PkgName, .InstalledVersion, (.FixedVersion // "-")] ]
    | unique | .[] | @tsv' "$1"
}

summary() {
  local report="$1" image="$2" image_id="$3"
  echo "### Trivy 이미지 스캔"
  echo
  echo "- 이미지: \`$image\` (\`${image_id}\`)"
  if ! verify_report "$report" "$image" "$image_id" > /dev/null; then
    echo "- 결과: **보고서 검증 실패** — 판정하지 않는다. 실행 로그를 본다"
    return 1
  fi
  local blocked
  blocked="$(blocked_rows "$report")"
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
    [ .Results[] | (.Vulnerabilities // [])[] ] as $v
    | ["CRITICAL","HIGH","MEDIUM","LOW","UNKNOWN"][] as $s
    | ($v | map(select(.Severity == $s))) as $m
    | "| \($s) | \($m | length) | \($m | map(select((.FixedVersion // "") != "")) | length) |"' "$report"
  echo
  local rows
  rows="$(jq -r '
    [ .Results[] | (.Vulnerabilities // [])[] | select(.Severity == "CRITICAL" or .Severity == "HIGH")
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
    if [ "$n" -gt 100 ]; then echo; echo "(100건까지만 표시. 전체는 trivy-report artifact)"; fi
    echo
    echo "</details>"
  fi
  local suppressed
  suppressed="$(jq -r '[ .Results[] | (.ExperimentalModifiedFindings // [])[] | select(.Status == "ignored")
      | "\(.Finding.VulnerabilityID // "?") \(.Finding.PkgName // "")" ] | unique | .[]' "$report")"
  if [ -n "$suppressed" ]; then
    echo
    echo "예외로 판정에서 뺀 항목(.github/trivyignore.yaml):"
    while IFS= read -r line; do echo "- $line"; done <<< "$suppressed"
  fi
}

gate() {
  local report="$1" image="$2" image_id="$3"
  verify_report "$report" "$image" "$image_id"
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
  check-ignore) [ $# -eq 1 ] || die "usage: check-ignore <file>"; check_ignore "$@" ;;
  verify-report) [ $# -eq 3 ] || die "usage: verify-report <report.json> <image> <image-id>"; verify_report "$@" && echo "보고서 확인: $1" ;;
  summary) [ $# -eq 3 ] || die "usage: summary <report.json> <image> <image-id>"; summary "$@" ;;
  gate) [ $# -eq 3 ] || die "usage: gate <report.json> <image> <image-id>"; gate "$@" ;;
  *) echo "usage: $0 {check-ignore|verify-report|summary|gate} ..." >&2; exit 2 ;;
esac
