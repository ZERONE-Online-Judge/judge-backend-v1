"""Local preflight on unpublished contest materials. Findings are evidence, not a plagiarism verdict."""

import hashlib
import json
import re
from collections import defaultdict
from itertools import combinations

from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.orm_models import (
    ProblemAssetRow,
    SubmissionRow,
    VerificationExecutionRow,
    VerificationRunRow,
)
from app.services import verification_ai
from app.services.verification_execution import expectation_matches

# Reference tasks are examples of the pattern, never an assertion of copying.
PATTERNS = (
    ("사칙연산", "구현", 1000, "A+B", r"(?<![a-z])a\s*\+\s*b(?![a-z])|두 (?:정수|수).{0,80}합을 출력"),
    ("순차 출력", "구현", 2741, "N 찍기", r"1부터\s*N까지.{0,30}(?:한 줄|출력)|N 찍기"),
    ("정렬", "정렬", 2751, "수 정렬하기 2", r"오름차순으로 (?:정렬|출력)|수 정렬하기"),
    (
        "최장 증가 부분 수열",
        "동적 계획법",
        11053,
        "가장 긴 증가하는 부분 수열",
        r"가장 긴 증가|최장 증가|longest increasing subsequence",
    ),
    ("최대 연속 부분합", "동적 계획법", 1912, "연속합", r"연속합|연속된? .{0,40}합.{0,40}최대"),
    ("그래프 탐색", "그래프", 1260, "DFS와 BFS", r"\bDFS\b|\bBFS\b|깊이 우선|너비 우선"),
    ("최단 경로", "그래프", 1753, "최단경로", r"최단\s*경로|다익스트라|shortest path"),
    ("구간 합", "자료 구조", 2042, "구간 합 구하기", r"구간\s*합|세그먼트 트리|펜윅 트리"),
    ("최소 공통 조상", "트리", 11438, "LCA", r"최소 공통 조상|\bLCA\b"),
    ("고정 출력", "구현", 2557, "Hello World", r"hello world|입력.{0,8}없.{0,100}그대로 출력"),
)
TOPICS = {
    "수학": "정수|약수|방정식|소수|배수",
    "문자열": "문자열|팰린드롬|접두사|접미사",
    "그리디": "그리디|탐욕적|greedy",
    "이분 탐색": "이분 탐색|이진 탐색|binary search",
    "동적 계획법": r"동적 계획|\bdp\b|점화식",
    "정수론": "최대공약수|최소공배수|나머지 정리|소인수",
    "그래프": "그래프|정점|간선",
    "트리": "트리|부모 노드",
    "조합론": "경우의 수|순열|조합",
    "기하": "좌표|선분|다각형",
    "자료 구조": "스택|큐|힙",
    "게임 이론": "최적의 전략|번갈아",
}
WORDING = {
    "높야아": "높아야",
    "됬": "됐",
    "되었다면은": "되었다면",
    "할수 있": "할 수 있",
    "할수 없": "할 수 없",
    "할 수있": "할 수 있",
    "되어진다": "된다",
    "되어있": "되어 있",
    "되있는": "되어 있는",
    "갯수": "개수",
    "몇개": "몇 개",
    "몇번째": "몇 번째",
    "첫번째": "첫 번째",
    "두번째": "두 번째",
    "세번째": "세 번째",
    "각각의 각": "각",
    "주어 진다": "주어진다",
    "입력받은후": "입력받은 후",
    "구하시오요": "구하시오",
    "반듯이": "반드시",
    "만족하고 있음이 보장된다": "만족한다",
    "않된다": "안 된다",
    "<=": "≤",
    ">=": "≥",
    "!=": "≠",
}


def document(text):
    if text.startswith("<!--ZOJ_META:"):
        raw, marker, body = text[13:].partition("-->")
        if marker:
            try:
                meta = json.loads(raw)
                if isinstance(meta, dict):
                    return body.strip(), meta
            except ValueError:
                pass
    return text.strip(), {}


def text_hashes(value):
    # The editor may omit a final newline, while the packaged file includes one.
    raw = value.removesuffix("\n")
    return {hashlib.sha256((raw + suffix).encode()).hexdigest() for suffix in ("", "\n")}


def analyze(problem, cases, roles, runs):
    findings, similar, tags = [], [], []

    def add(area, reason, example="", error=False):
        findings.append({"area": area, "reason": reason, "example": example, "error": error})

    versions = {
        problem.default_statement_language: problem.statement,
        **{k: v.get("statement", "") for k, v in (problem.statement_translations or {}).items()},
    }
    original, source_meta = document(problem.statement)
    outputs = defaultdict(list)
    for order, inp, out, *_ in cases:
        outputs[inp].append((order, out))
    for lang, raw in versions.items():
        body, meta = document(raw)
        if raw.startswith("<!--ZOJ_META:") and body.startswith("<!--ZOJ_META:"):
            add("지문", "지문 메타데이터가 손상되어 예제와 입출력 설명을 읽을 수 없습니다.", lang, True)
        if not body:
            add("지문", "문제 본문이 비어 있습니다.", lang, True)
        for key, label, pattern in (
            ("inputDescription", "입력", r"입력|input"),
            ("outputDescription", "출력", r"출력|output"),
        ):
            if not str(meta.get(key) or "").strip() and not re.search(pattern, body, re.IGNORECASE):
                add("지문", "입출력 설명을 확인하세요.", f"{lang} · {label}")
        examples = meta.get("examples")
        if not isinstance(examples, list):
            examples = []
        if not examples and not re.search(r"예제|sample", body, re.IGNORECASE):
            add("지문", "예제 입력과 출력을 찾지 못했습니다.", lang)
        if lang != problem.default_statement_language:
            base = source_meta.get("examples") or []

            def pairs(sample):
                return [(ex.get("input"), ex.get("output")) for ex in sample if isinstance(ex, dict)]

            if isinstance(base, list) and pairs(base) != pairs(examples):
                add("예제", "원문과 번역본의 예제 수 또는 입출력이 다릅니다.", lang)
        for i, example in enumerate(examples, 1):
            if not isinstance(example, dict):
                add("예제", "예제 형식을 확인하세요.", f"{lang} · #{i}", True)
                continue
            inp = str(example.get("input") or "").replace("\r\n", "\n")
            out = str(example.get("output") or "").replace("\r\n", "\n")
            if not out.strip():
                add("예제", "예제 출력이 비어 있습니다.", f"{lang} · #{i}")
            matched = [case for key in text_hashes(inp) for case in outputs.get(key, [])]
            if matched and text_hashes(out).isdisjoint(value for _, value in matched):
                add(
                    "테스트",
                    "예제와 같은 입력의 기대 출력이 다릅니다. 복수 정답 또는 공백 차이인지 확인하세요.",
                    f"{lang} · 예제 #{i} · 테스트 #{matched[0][0]}",
                )
            for field in ("input", "output"):
                text = str(example.get(field) or "").replace("\r\n", "\n")
                ref = f"{lang} · #{i} · {field}"
                if re.search(r"[^ -~\n]", text):
                    add("예제", "허용 범위를 벗어난 입출력 문자가 있습니다.", ref, True)
                if re.search(r" +$", text, re.MULTILINE):
                    add("예제", "줄 끝의 공백을 확인하세요.", ref)
        title = (
            problem.title
            if lang == problem.default_statement_language
            else problem.statement_translations[lang].get("title")
        )
        for field, source in (
            ("제목", title),
            ("본문", body),
            ("입력", meta.get("inputDescription")),
            ("출력", meta.get("outputDescription")),
            ("힌트", meta.get("note")),
        ):
            text = str(source or "")[:100000]
            if text.count("`" * 3) % 2:
                add("지문", "코드 블록을 닫는 기호를 확인하세요.", f"{lang} · {field}")
            prose = re.sub(
                r"```.*?```|`[^`\n]*`|\$[^$\n]*\$",
                lambda m: " " * len(m[0]) if "\n" not in m[0] else "\n" * m[0].count("\n"),
                text,
                flags=re.DOTALL,
            )
            for before, after in WORDING.items():
                pos = prose.find(before)
                if pos >= 0:
                    line = prose.count("\n", 0, pos) + 1
                    add(
                        "표현",
                        f"{before} → {after}",
                        f"{lang} · {field} L{line} · {prose[max(0, pos - 15) : pos + len(before) + 15]}",
                    )
            if re.search(r"(?:int|long long)\s*(?:의 )?범위", prose):
                add("지문", "자료형 대신 수의 범위를 명시하세요.", f"{lang} · {field}")
    topic = (
        problem.title + " " + original[:30000] + " " + str(source_meta.get("outputDescription", ""))[:3000]
    ).lower()
    for name, tag, number, title, pattern in PATTERNS:
        if re.search(pattern, topic, re.IGNORECASE):
            similar.append({"label": f"BOJ {number} · {title}", "reason": name, "number": number})
            tags.extend([tag, name])
    tags.extend(k for k, pattern in TOPICS.items() if re.search(pattern, topic))
    if re.search("랜덤|무작위|추첨|운에 따라", topic):
        add("유형", "운에 따라 판정이 달라질 가능성을 확인하세요.")
    if not problem.editorial.strip():
        add("해설", "등록된 해설이 없습니다.")
    if not cases:
        add("테스트", "활성 테스트가 없습니다.", error=True)
    seen = {}
    for order, inp, out, *_ in cases:
        if inp in seen:
            prev, expected = seen[inp]
            reason = "같은 입력의 기대 출력이 다릅니다." if out != expected else "중복 테스트입니다."
            add("테스트", reason, f"#{prev} · #{order}")
        else:
            seen[inp] = (order, out)
    for role, label in (("validator", "Validator"), ("checker", "Checker"), ("main-solution", "Main")):
        if role not in roles:
            add("테스트", "등록된 파일을 찾지 못했습니다. 기본 채점 방식과 외부 검증 자료를 확인하세요.", label)
    if not runs:
        add("검증", "현재 버전에서 실행한 검증 풀이 기록이 없습니다.")
    for expected, actual, case, *result in runs:
        if actual in verification_ai.PENDING:
            add("검증", "검증 풀이 채점이 끝난 뒤 다시 확인하세요.", actual, True)
        elif not (result[0] if result else actual == expected):
            add(
                "검증",
                "검증 풀이가 예상 판정 또는 전체 테스트 완료 조건을 충족하지 못했습니다.",
                f"{expected} → {actual}" + (f" · #{case}" if case else ""),
                True,
            )
    return {"tags": list(dict.fromkeys(tags)), "similar": similar, "findings": findings, "runs": len(runs)}


def current_runs(db, problems, active_sets, cases, assets):
    """Use the judge's full-suite policy for the latest run of each active file."""
    executions = defaultdict(list)
    if not problems:
        return executions
    contexts = {}
    latest = {}
    query = (
        select(VerificationRunRow, SubmissionRow.status, SubmissionRow.failed_testcase_order)
        .join(SubmissionRow, VerificationRunRow.submission_id == SubmissionRow.submission_id)
        .join(ProblemAssetRow, VerificationRunRow.asset_id == ProblemAssetRow.asset_id)
        .where(
            VerificationRunRow.problem_id.in_(problems),
            ProblemAssetRow.asset_status == "active",
            VerificationRunRow.context_hash.is_not(None),
        )
        .order_by(VerificationRunRow.created_at.desc(), VerificationRunRow.submission_id)
    )
    for run, status, order in db.execute(query):
        pid = run.problem_id
        if run.asset_id in latest:
            continue
        if pid not in contexts:
            active = active_sets[pid]
            tests = cases[active.testcase_set_id] if active else []
            contexts[pid] = verification_ai.digest(
                verification_ai.build_context(problems[pid], active, tests, assets[pid])
            )
        if contexts[pid] == run.context_hash:
            latest[run.asset_id] = (run, status, order)
    if not latest:
        return executions
    details = {
        row.submission_id: row
        for row in db.scalars(
            select(VerificationExecutionRow)
            .options(load_only(VerificationExecutionRow.full_suite_complete, VerificationExecutionRow.results))
            .where(
                VerificationExecutionRow.submission_id.in_([run.submission_id for run, _, _ in latest.values()])
            )
        )
    }
    for run, status, order in latest.values():
        match = expectation_matches(run.expected_status, status, details.get(run.submission_id))
        executions[run.problem_id].append((run.expected_status, status, order, match))
    return executions


def reports(problems, tests, roles, executions):
    result = {pid: analyze(p, tests[pid], roles[pid], executions[pid]) for pid, p in problems.items()}
    tokens = {}
    for pid, p in problems.items():
        text = re.sub(r"\W", "", document(p.statement)[0].lower())[:12000]
        tokens[pid] = {text[i : i + 5] for i in range(len(text) - 4)}
    for a, b in combinations(problems, 2):
        left, right = tokens[a], tokens[b]
        if not left or not right:
            continue
        common = len(left & right)
        overlap = common / (len(left) + len(right) - common)
        if overlap >= 0.45:
            for target, other in ((a, b), (b, a)):
                p = problems[other]
                result[target]["similar"].append(
                    {
                        "label": f"{p.problem_code} · {p.title}",
                        "reason": f"지문 5글자 묶음 일치율 {overlap:.0%}",
                        "number": None,
                    }
                )
    for report in result.values():
        errors = sum(item["error"] for item in report["findings"])
        report["errors"] = errors
        report["quality"] = (
            "수정 필요" if errors else "검토 필요" if report["findings"] or report["similar"] else "기본 점검 통과"
        )
        report["warnings"] = len(report["findings"]) - errors
        report["reason"] = (
            "확정 오류나 미완료 검증을 해결한 뒤 다시 검수하세요."
            if errors
            else "지문·테스트 점검 결과와 유사 문제를 대조한 뒤 최종 판단이 필요합니다."
            if report["similar"]
            else "표시된 항목을 직접 확인하고 판단 근거를 기록하세요."
            if report["warnings"]
            else "등록된 자료와 검증 풀이에서 이상이 발견되지 않았습니다. 독창성과 난이도는 직접 확인하세요."
        )
        reasons = list(dict.fromkeys(f["reason"] for f in report["findings"] if f["error"] or not errors))
        if reasons:
            report["reason"] = " ".join(reasons[:2]) + " " + report["reason"]
        report["findings"].sort(key=lambda f: not f["error"])
        report["findings"] = report["findings"][:50]
    return result
