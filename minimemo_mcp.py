# -*- coding: utf-8 -*-
"""미니메모 MCP 서버 (2단계: stdio, 공식 Python mcp SDK 사용).

연결한 AI가 미니메모의 notes.json을 읽고 쓸 수 있게 하는 MCP 서버.
데이터 접근과 노트 규칙은 minimemo_core가 담당하고, 여기는 도구 노출만 한다.

실행:
  python minimemo_mcp.py [--data-dir DIR]

도구 (전부 notes_ / checklist_ 접두사):
  읽기  notes_list / notes_search / notes_get / checklist_get
  쓰기  notes_add / notes_archive / notes_activate
        / checklist_add / checklist_set_state
  수정·삭제 도구는 없다. AI는 기존 메모의 내용을 고치거나 지울 수 없다
  (체크리스트 항목 추가·상태 변경만 예외).

규칙:
- 모든 조회는 코어의 public_view를 거치므로 비밀번호 잠금 메모는
  본문과 실제 제목이 나가지 않는다.
- notes_add 기본값은 보관함이며, 출처(origin/ai_name/ai_at)는 코어가
  강제 기록한다. ai_name은 환경변수 MINIMEMO_AI_NAME(기본 'AI').
- 모든 쓰기 호출은 데이터 폴더의 mcp_audit.jsonl에 1줄씩 남긴다.
  읽기 호출은 기록하지 않는다.
- 환경변수 MINIMEMO_MCP_READONLY=1이면 쓰기 도구를 tools/list에서
  제외한다 (읽기 무료 / 쓰기 Pro 경계의 기술적 토대). 이 동작이
  라이선스 게이트보다 먼저 적용된다.
- 라이선스 게이트(minimemo_license): 쓰기 도구는 Pro/체험 상태에서만
  동작하고, 읽기 도구도 복수 연결 게이트(무료는 AI 1개만)를 받는다.
  차단 시 사유를 문장으로 돌려줘 AI가 사용자에게 설명할 수 있게 한다.
- 환경변수 MINIMEMO_MCP_SELFTEST=1이면 온보딩 연결 테스트 모드다.
  연결 레지스트리에 이름을 남기지 않고 게이트도 점검(probe)으로 받아,
  테스트가 사용자의 실제 AI 연결을 밀어내지 않는다.
"""
import json
import os
import sys
from datetime import datetime

from mcp.server.fastmcp import FastMCP

import minimemo_license
from minimemo_core import (
    CHECK_STATE_CANONICAL,
    checklist_body_hash,
    checklist_progress,
    is_locked,
    load_payload,
    local_settings,
    mutate,
    new_ai_note,
    now_str,
    parse_checklist,
    public_view,
    resolve_data_file,
)

READONLY = os.environ.get("MINIMEMO_MCP_READONLY") == "1"
SELFTEST = os.environ.get("MINIMEMO_MCP_SELFTEST") == "1"
AI_NAME = os.environ.get("MINIMEMO_AI_NAME") or "AI"

_data_dir = None
for i, arg in enumerate(sys.argv):
    if arg == "--data-dir" and i + 1 < len(sys.argv):
        _data_dir = sys.argv[i + 1]
DATA_FILE = resolve_data_file(_data_dir)
AUDIT_FILE = os.path.join(os.path.dirname(DATA_FILE), "mcp_audit.jsonl")

server = FastMCP("minimemo")


def _require_data_file():
    if not os.path.exists(DATA_FILE):
        raise ValueError("notes.json을 찾을 수 없습니다: " + DATA_FILE)


def _gate(write):
    """라이선스 게이트. 차단은 사유 문장을 도구 오류로 돌려준다.

    판정 자체가 예외로 무너지면 minimemo_license가 fail-open으로
    허용하므로, 여기서 막히는 경우는 확정된 차단 사유뿐이다.
    """
    acc = minimemo_license.check_access(DATA_FILE, AI_NAME, write=write,
                                        probe=SELFTEST)
    if not acc["allowed"]:
        raise ValueError(acc["message"])


def _audit(tool, note_id, **extra):
    entry = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "tool": tool,
        "note_id": note_id,
        "ai_name": AI_NAME,
    }
    entry.update(extra)
    with open(AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _checklist_summary(note):
    """잠기지 않았고 체크 항목이 있으면 진행 dict, 아니면 None."""
    if is_locked(note):
        return None
    prog = checklist_progress(note.get("text") or "")
    if prog["total"] <= 0:
        return None
    return {k: prog[k] for k in ("total", "todo", "doing", "done")}


def _enrich_view(view, note):
    """public_view 결과에 checklist 진행을 붙인다 (잠긴 메모 제외)."""
    summary = _checklist_summary(note)
    if summary is None:
        return view
    out = dict(view)
    out["checklist"] = summary
    return out


def _find_note(payload, note_id):
    for n in payload.get("notes", []):
        if n.get("id") == note_id:
            return n
    return None


# ---------- 읽기 도구 ----------

@server.tool()
def notes_list(include_archived: bool = True, folder: str = "") -> dict:
    """미니메모 목록을 최근 수정순으로 돌려준다 (본문 제외).

    include_archived=False면 보관함 메모를 빼고, folder를 주면
    그 폴더의 메모만 돌려준다. 잠긴 메모는 제목이 가려진 채로 나온다.
    체크 항목이 있는 메모에는 checklist 진행 요약이 붙는다.
    """
    _require_data_file()
    _gate(write=False)
    payload = load_payload(DATA_FILE)
    notes = payload.get("notes", [])
    if not include_archived:
        notes = [n for n in notes if not n.get("archived")]
    if folder:
        notes = [n for n in notes if (n.get("folder") or "") == folder]
    notes = sorted(notes, key=lambda n: n.get("updated_at") or "", reverse=True)
    return {"count": len(notes),
            "notes": [_enrich_view(public_view(n, with_body=False), n)
                      for n in notes]}


@server.tool()
def notes_search(query: str) -> dict:
    """제목과 본문에서 검색어를 찾는다.

    잠긴 메모는 본문이 검색 대상에서 제외되며(폴더명만 매칭),
    결과에서도 본문이 나가지 않는다.
    체크 항목이 있는 메모에는 checklist 진행 요약이 붙는다.
    """
    _require_data_file()
    _gate(write=False)
    payload = load_payload(DATA_FILE)
    q = query.lower()
    out = []
    for n in payload.get("notes", []):
        if is_locked(n):
            hay = (n.get("folder") or "").lower()
        else:
            hay = ((n.get("text") or "") + " " + (n.get("folder") or "")).lower()
        if q in hay:
            out.append(_enrich_view(public_view(n), n))
    out.sort(key=lambda v: v["updated_at"], reverse=True)
    return {"count": len(out), "notes": out}


@server.tool()
def notes_get(note_id: str) -> dict:
    """id로 메모 1건을 돌려준다. 잠긴 메모는 본문 없이 메타만 나간다.

    체크 항목이 있으면 checklist 진행 요약이 붙는다 (잠긴 메모 제외).
    """
    _require_data_file()
    _gate(write=False)
    payload = load_payload(DATA_FILE)
    for n in payload.get("notes", []):
        if n.get("id") == note_id:
            return _enrich_view(public_view(n), n)
    raise ValueError("해당 id의 메모가 없습니다: " + note_id)


@server.tool()
def checklist_get(note_id: str) -> dict:
    """메모의 체크리스트 항목을 돌려준다.

    반환: note_id, body_hash, items[{index, line, state, text}].
    index는 체크 항목만의 1부터 순번, line은 본문 줄 번호.
    잠긴 메모면 오류를 돌려준다.
    """
    _require_data_file()
    _gate(write=False)
    payload = load_payload(DATA_FILE)
    note = _find_note(payload, note_id)
    if note is None:
        raise ValueError("해당 id의 메모가 없습니다: " + note_id)
    if is_locked(note):
        raise ValueError("잠긴 메모의 체크리스트는 읽을 수 없습니다.")
    body = note.get("text") or ""
    items = []
    for i, it in enumerate(parse_checklist(body), start=1):
        items.append({
            "index": i,
            "line": it["line_no"],
            "state": it["state"],
            "text": it["text"],
        })
    return {
        "note_id": note_id,
        "body_hash": checklist_body_hash(body),
        "items": items,
    }


# ---------- 쓰기 도구 (READONLY면 등록 자체를 하지 않는다) ----------

def _set_archived(note_id, archived):
    def do(payload):
        for n in payload.get("notes", []):
            if n.get("id") == note_id:
                n["archived"] = archived
                n["updated_at"] = now_str()
                return public_view(n, with_body=False)
        raise ValueError("해당 id의 메모가 없습니다: " + note_id)

    return mutate(DATA_FILE, do)


def notes_add(text: str, folder: str = "AI", show: bool = False,
              starred: bool = False) -> dict:
    """새 메모를 추가한다. 기본은 보관함 등록이며 show=True면 화면에 바로 표시.

    출처(origin/ai_name/ai_at)는 자동 기록된다.
    """
    _require_data_file()
    _gate(write=True)
    if not text.strip():
        raise ValueError("빈 메모는 만들지 않습니다.")
    # CLI와 같은 규칙: 앱 설정(ai_default_show)이 켜져 있으면 기본이 화면 표시.
    if not show and local_settings().get("ai_default_show"):
        show = True
    note = new_ai_note(text, folder=folder, starred=starred,
                       archived=not show, ai_name=AI_NAME)

    def do(payload):
        payload.setdefault("notes", []).append(note)
        return public_view(note)

    result = mutate(DATA_FILE, do)
    _audit("notes_add", note["id"])
    return result


def notes_archive(note_id: str) -> dict:
    """메모를 보관함으로 보낸다 (삭제가 아니며 언제든 다시 활성화 가능)."""
    _require_data_file()
    _gate(write=True)
    result = _set_archived(note_id, True)
    _audit("notes_archive", note_id)
    return result


def notes_activate(note_id: str) -> dict:
    """보관함의 메모를 화면 표시 상태로 되돌린다."""
    _require_data_file()
    _gate(write=True)
    result = _set_archived(note_id, False)
    _audit("notes_activate", note_id)
    return result


def checklist_add(note_id: str, text: str, state: str = "todo",
                  body_hash: str = None) -> dict:
    """메모 본문 끝에 체크 항목을 추가한다. 형식: "- [ ] text" (상태에 맞는 표식).

    body_hash가 주어졌는데 현재 본문과 다르면 충돌 오류를 돌려주고 쓰지 않는다.
    잠긴 메모는 거부한다.
    """
    _require_data_file()
    _gate(write=True)
    if state not in CHECK_STATE_CANONICAL:
        raise ValueError("state는 todo/doing/done 중 하나여야 합니다.")

    def do(payload):
        note = _find_note(payload, note_id)
        if note is None:
            raise ValueError("해당 id의 메모가 없습니다: " + note_id)
        if is_locked(note):
            raise ValueError("잠긴 메모의 체크리스트는 수정할 수 없습니다.")
        body = note.get("text") or ""
        if body_hash is not None and checklist_body_hash(body) != body_hash:
            raise ValueError("충돌: 본문이 변경되었습니다.")
        mark = CHECK_STATE_CANONICAL[state]
        line = f"- {mark}{text}"
        if body and not body.endswith("\n"):
            new_body = body + "\n" + line
        elif body:
            new_body = body + line
        else:
            new_body = line
        note["text"] = new_body
        note["updated_at"] = now_str()
        items = parse_checklist(new_body)
        added = items[-1]
        return {
            "note_id": note_id,
            "item": {
                "index": len(items),
                "line": added["line_no"],
                "state": added["state"],
                "text": added["text"],
            },
            "body_hash": checklist_body_hash(new_body),
        }

    result = mutate(DATA_FILE, do)
    _audit("checklist_add", note_id, text=text, state=state,
           index=result["item"]["index"])
    return result


def checklist_set_state(note_id: str, index: int, expected_text: str,
                        expected_state: str, new_state: str,
                        body_hash: str) -> dict:
    """체크 항목의 표식만 바꾼다.

    사전조건(해시, 항목 순번의 현재 text와 state)이 하나라도 다르면
    충돌 오류를 돌려주고 쓰지 않는다. 잠긴 메모는 거부한다.
    """
    _require_data_file()
    _gate(write=True)
    if new_state not in CHECK_STATE_CANONICAL:
        raise ValueError("new_state는 todo/doing/done 중 하나여야 합니다.")
    if expected_state not in CHECK_STATE_CANONICAL:
        raise ValueError("expected_state는 todo/doing/done 중 하나여야 합니다.")

    def do(payload):
        note = _find_note(payload, note_id)
        if note is None:
            raise ValueError("해당 id의 메모가 없습니다: " + note_id)
        if is_locked(note):
            raise ValueError("잠긴 메모의 체크리스트는 수정할 수 없습니다.")
        body = note.get("text") or ""
        if checklist_body_hash(body) != body_hash:
            raise ValueError("충돌: 본문이 변경되었습니다.")
        items = parse_checklist(body)
        if index < 1 or index > len(items):
            raise ValueError(f"충돌: 항목 순번이 없습니다 ({index}).")
        item = items[index - 1]
        if item["text"] != expected_text or item["state"] != expected_state:
            raise ValueError("충돌: 항목의 text/state가 일치하지 않습니다.")
        lines = body.splitlines()
        line_idx = item["line_no"] - 1
        old_line = lines[line_idx]
        new_mark = CHECK_STATE_CANONICAL[new_state]
        new_line = item["indent"] + item["dash"] + new_mark + item["text"]
        lines[line_idx] = new_line
        new_body = "\n".join(lines)
        if body.endswith("\n"):
            new_body += "\n"
        note["text"] = new_body
        note["updated_at"] = now_str()
        return {
            "note_id": note_id,
            "index": index,
            "before": old_line,
            "after": new_line,
            "body_hash": checklist_body_hash(new_body),
        }

    result = mutate(DATA_FILE, do)
    _audit("checklist_set_state", note_id, index=index,
           expected_text=expected_text, expected_state=expected_state,
           new_state=new_state, before=result["before"], after=result["after"])
    return result


if not READONLY:
    server.tool()(notes_add)
    server.tool()(notes_archive)
    server.tool()(notes_activate)
    server.tool()(checklist_add)
    server.tool()(checklist_set_state)


def main():
    """MCP 서버 실행 진입점. 단독 실행과 minimemo_main.py(--mcp)가 함께 쓴다."""
    # 서버가 동작을 시작했다는 것 자체를 연결 레지스트리에 남긴다
    # (복수 연결 판정의 등장 기록). 실패해도 서버 시작을 막지 않는다.
    # 연결 테스트(SELFTEST)는 레지스트리를 오염시키지 않게 건너뛴다.
    if not SELFTEST:
        try:
            minimemo_license.register_connection(DATA_FILE, AI_NAME)
        except Exception:
            pass
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
