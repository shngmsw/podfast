"""書き出した音声を文字起こしし直し、カットのつなぎ目ごとに前後の発言を並べる。

元音声の文字起こしではなく、実際に書き出した音声を読むことで、
言いかけの残り・受け手が切られた発言・前振りが消えた話を見つける。

使い方:
  python step09b_render_check.py --run ../runs/{run_id}
  python step09b_render_check.py --run ../runs/{run_id} --audition 3,7 --output-mp3 fixed.mp3
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

SR = 44100


def fmt(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def transcribe(audio: Path, cache: Path) -> list[dict]:
    if cache.exists() and cache.stat().st_mtime > audio.stat().st_mtime:
        return json.loads(cache.read_text(encoding="utf-8"))
    from faster_whisper import WhisperModel
    try:
        model = WhisperModel("large-v3", device="cuda", compute_type="float16")
    except Exception:
        model = WhisperModel("large-v3", device="cpu", compute_type="int8")
    segs, _ = model.transcribe(str(audio), language="ja", vad_filter=True, beam_size=5,
                               condition_on_previous_text=False)
    rows = []
    for s in segs:
        rows.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()})
        print(f"  {fmt(s.start)} {s.text.strip()}", flush=True)
    cache.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return rows


def find_seams(run: Path, min_removed: float) -> list[dict]:
    keeps = json.loads((run / "step08_cut_proposal/cut_proposal.json").read_text(encoding="utf-8"))["keep_segments"]
    retake = json.loads((run / "step06_retake/retake_result.json").read_text(encoding="utf-8"))
    sections = [r for r in retake.get("retakes", []) if r.get("type") == "section_cut"]
    pauses_path = run / "pauses.json"
    pauses = json.loads(pauses_path.read_text()) if pauses_path.exists() else []

    seams, acc = [], 0.0
    for prev, nxt in zip(keeps, keeps[1:]):
        acc += prev["end"] - prev["start"]
        removed = nxt["start"] - prev["end"]
        section = next((s for s in sections if s["start"] < nxt["start"] and s["end"] > prev["end"]), None)
        if removed < min_removed and not section:
            continue
        edited = acc + sum(a for p, a in pauses if p < acc - 1e-6)
        seams.append({"edited": round(edited, 2), "orig_from": round(prev["end"], 2), "orig_to": round(nxt["start"], 2),
                      "removed": round(removed, 1), "kind": "section_cut" if section else "silence/filler",
                      "note": section.get("note", "") if section else ""})
    return seams


def window_text(rows: list[dict], a: float, b: float) -> str:
    return " / ".join(r["text"] for r in rows if r["end"] > a and r["start"] < b)


def write_report(seams: list[dict], rows: list[dict], out: Path, span: float) -> None:
    lines = ["# つなぎ目の点検", "",
             "書き出した音声の文字起こし。各つなぎ目の前後を読み、次の3つを探す。", "",
             "- 言いかけが残っている（カットの前の終わり、後ろの頭の両方）",
             "- 受け手の話が切られて、相づちや返事だけが残っている",
             "- 切った話題を後ろの発言が指している（「それ」「さっきの」、前振りのない結論）", ""]
    for i, s in enumerate(seams, 1):
        t = s["edited"]
        lines += [f"## {i}. {fmt(t)}  {s['kind']}  {s['removed']}秒カット  {s['note']}".rstrip(), "",
                  f"- 前: {window_text(rows, t - span, t)}",
                  f"- 後: {window_text(rows, t, t + span)}", ""]
    out.write_text("\n".join(lines), encoding="utf-8")


def load(audio: Path, a: float, b: float) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(max(a, 0)), "-t", str(b - max(a, 0)), "-i", str(audio),
                          "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def write_audition(audio: Path, seams: list[dict], picks: list[int], out: Path, span: float) -> None:
    t = np.arange(int(SR * 0.25)) / SR
    beep = (0.2 * np.sin(2 * np.pi * 880 * t)).astype(np.float32)
    gap = np.zeros(int(SR * 0.6), np.float32)
    parts = []
    for i in picks:
        e = seams[i - 1]["edited"]
        parts += [beep, gap, load(audio, e - span, e + span), gap]
    pcm = np.concatenate(parts)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-",
                    "-c:a", "libmp3lame", "-b:a", "192k", str(out)], input=pcm.tobytes(), check=True)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--audio", help="点検する音声（既定は runs/{id}/output.mp3）")
    ap.add_argument("--min-removed", type=float, default=3.0, help="この秒数以上を切ったつなぎ目だけを見る")
    ap.add_argument("--span", type=float, default=20.0, help="つなぎ目の前後に並べる秒数")
    ap.add_argument("--audition", help="試聴ファイルに入れるつなぎ目の番号（カンマ区切り）")
    ap.add_argument("--audition-span", type=float, default=12.0)
    ap.add_argument("--output-mp3", help="試聴ファイルの出力先")
    a = ap.parse_args()

    run = Path(a.run)
    audio = Path(a.audio) if a.audio else run / "output.mp3"
    out_dir = run / "step09b_render_check"
    out_dir.mkdir(exist_ok=True)

    seams = find_seams(run, a.min_removed)
    (out_dir / "seams.json").write_text(json.dumps(seams, ensure_ascii=False, indent=1), encoding="utf-8")

    if a.audition:
        picks = [int(x) for x in a.audition.split(",")]
        mp3 = Path(a.output_mp3) if a.output_mp3 else out_dir / "audition.mp3"
        write_audition(audio, seams, picks, mp3, a.audition_span)
        print(f"試聴ファイル: {mp3}（{len(picks)}か所、各箇所の前にビープ）")
        return

    print(f"文字起こし中: {audio}")
    rows = transcribe(audio, out_dir / "output_stt.json")
    write_report(seams, rows, out_dir / "seams.md", a.span)
    n_sec = sum(s["kind"] == "section_cut" for s in seams)
    print(f"つなぎ目 {len(seams)}か所（話題カット {n_sec}） → {out_dir / 'seams.md'}")


if __name__ == "__main__":
    main()
