#!/usr/bin/env python3
"""
Gemini Mobile Agent Tester
Autonomous visual mobile QA runner using Google Gemini Multimodal API and ADB.
"""

import argparse
import base64
import json
import os
import re
import struct
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None


BASE_SYSTEM_PROMPT = """You are an expert autonomous Mobile QA Tester.
You will inspect a mobile application screenshot.
Your goal is to test the app, discover UI/UX bugs, and decide the next action.

Inspect the visual interface for:
1. Truncated text or ugly label clipping (...)
2. Elements overlapping or unclickable buttons
3. Color contrast issues (especially in dark mode)
4. Desktop artifacts (e.g. keyboard shortcuts Ctrl+S on mobile)
5. Layout clipping or broken RTL alignment

Return your answer strictly in valid JSON format:
All coordinate parameters (`x`, `y`, `x1`, `y1`, `x2`, `y2`) MUST use a normalized `0` to `1000` scale relative to the screenshot (`0` = left/top edge, `1000` = right/bottom edge). Never output raw pixel values > 1000.
{
  "screen_name": "short_snake_case_slug",
  "bugs_found": ["description of bug 1"],
  "observation": "Brief summary of current screen state",
  "action": "tap" | "swipe" | "text" | "key" | "finish",
  "params": {
    "x": 500, "y": 650,
    "x1": 500, "y1": 750, "x2": 500, "y2": 250,
    "text": "sample text",
    "keycode": 4
  },
  "reason": "Why this action is chosen"
}
"""

MYTEKNO_GUIDED_ADDENDUM = """
MODE: Guided Full-Menu Screenshot Capture for MyTekno (TeknoCust).
Target credentials (use when on Login screen):
- Username / No. WhatsApp: {username}
- Password: {password}

Follow this ordered checklist and move systematically without getting stuck:
1. login: Check the login fields carefully FIRST.
   - If Nomor WhatsApp OR Kata Sandi is ALREADY filled (even partially), DO NOT type into that field again.
   - Only tap & type into empty fields. After typing Kata Sandi, close the keyboard with `key` (`keycode: 4`) or submit with `key` (`keycode: 66`).
   - If the "Masuk ke Akun Saya" button is obscured or below the screen, `swipe` down (scroll down) or close keyboard (`keycode: 4`), then tap the center of "Masuk ke Akun Saya".
2. beranda: Inspect Dashboard/Beranda.
3. modal_speed_test: Open Speed Test modal from Beranda, inspect it, then close it (X / Tutup / keycode 4).
4. modal_perangkat_terhubung: Open Perangkat Terhubung modal, inspect it, then close it.
5. tab_kuota: Open Kuota tab, inspect usage & daily chart.
6. tab_pembayaran_tagihan: Open Pembayaran/Tagihan tab (sub-tab Tagihan).
7. tab_pembayaran_riwayat: Switch to Riwayat sub-tab inside Pembayaran.
8. tab_kendala_tiket: Open Kendala/Lapor tab (ticket list).
9. form_lapor_kendala: Open Lapor Kendala form (DO NOT submit spam; close/back after inspecting).
10. tab_kelola_wifi: Open WiFi tab, inspect connected or disconnected state.
11. tab_profil: Open Profil tab.
12. form_ganti_sandi: Expand Ganti Kata Sandi section in Profil (DO NOT change or submit password).
13. pusat_notifikasi: Open notification bell icon, inspect notifications, then go back.
14. kebijakan_privasi: Open Kebijakan Privasi in Profil, inspect it, then return "finish".

Use concise `screen_name` slugs matching the checklist above (e.g., `login`, `beranda`, `tab_kuota`).
Never submit destructive forms or change password. Check history of visited screens so you don't repeat menus unnecessarily.
"""


def build_system_prompt(scenario: str, username: str, password: str) -> str:
    if scenario == "mytekno_full_menu" and username:
        return BASE_SYSTEM_PROMPT + "\n" + MYTEKNO_GUIDED_ADDENDUM.format(
            username=username, password=password or username
        )
    return BASE_SYSTEM_PROMPT


def sanitize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", str(raw or "screen").lower()).strip("_")
    return slug[:40] or "screen"


def get_png_size(image_path: Path) -> Tuple[int, int]:
    try:
        data = image_path.read_bytes()
        if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    return 1080, 2400


def _parse_keys(*env_names: str) -> List[str]:
    keys: List[str] = []
    for name in env_names:
        raw = os.environ.get(name, "")
        for part in re.split(r"[\s,]+", raw.strip()):
            tok = part.strip()
            if tok and tok not in keys:
                keys.append(tok)
    return keys


def _parse_json_response(text: str) -> Dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start:end + 1])
        raise


def _call_openai_vision(
    endpoint: str,
    api_key: str,
    model: str,
    b64_img: str,
    system_prompt: str,
    prompt_text: str,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    payload = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt_text},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_img}"}},
                ],
            },
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "EdTeknoGuard-MobileQA/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)

    for use_json_fmt in (True, False):
        if not use_json_fmt:
            payload.pop("response_format", None)
        req = urllib.request.Request(
            endpoint, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                content = body["choices"][0]["message"]["content"]
                return _parse_json_response(content)
        except urllib.error.HTTPError as he:
            err_body = he.read().decode("utf-8", "replace")
            if use_json_fmt and he.code == 400 and "response_format" in err_body:
                continue
            raise RuntimeError(f"HTTP {he.code}: {err_body[:300]}")
    raise RuntimeError("OpenAI-compatible vision call failed")


class GeminiAgentTester:
    def __init__(
        self,
        api_key: str,
        output_dir: Path,
        persona: str,
        scenario: str = "free_explore",
        username: str = "",
        password: str = "",
        groq_keys: Optional[List[str]] = None,
        openrouter_keys: Optional[List[str]] = None,
    ):
        self.api_key = api_key
        self.groq_keys = groq_keys or []
        self.openrouter_keys = openrouter_keys or []
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.persona = persona
        self.scenario = scenario
        self.system_prompt = build_system_prompt(scenario, username, password)
        self.client = genai.Client(api_key=api_key) if (genai and api_key) else None
        self.resolved_model = None
        self.groq_idx = 0
        self.openrouter_idx = 0

    def run_adb(self, cmd_list: list) -> str:
        res = subprocess.run(["adb"] + cmd_list, capture_output=True, text=True, check=False)
        return res.stdout.strip()

    def capture_screenshot(self, step: int) -> Path:
        dest = self.output_dir / f"step_{step:02d}.png"
        try:
            with open(dest, "wb") as f:
                subprocess.run(["adb", "exec-out", "screencap", "-p"], stdout=f, check=True)
        except Exception as e:
            print(f"Warning: Screenshot failed: {e}")
        return dest

    @staticmethod
    def _to_pixel(val: Any, axis_size: int, default_norm: int) -> int:
        try:
            num = float(val)
        except (TypeError, ValueError):
            num = float(default_norm)
        num = max(0.0, min(1000.0, num))
        return max(0, min(axis_size - 1, int(round(num * axis_size / 1000.0))))

    def execute_action(self, action: str, params: Dict[str, Any], screen_size: Tuple[int, int] = (1080, 2400)) -> None:
        w, h = screen_size
        if action == "tap":
            px = self._to_pixel(params.get("x"), w, 500)
            py = self._to_pixel(params.get("y"), h, 500)
            print(f"ADB tap norm=({params.get('x')},{params.get('y')}) -> px=({px},{py}) on {w}x{h}")
            self.run_adb(["shell", "input", "tap", str(px), str(py)])
        elif action == "swipe":
            px1 = self._to_pixel(params.get("x1"), w, 500)
            py1 = self._to_pixel(params.get("y1"), h, 750)
            px2 = self._to_pixel(params.get("x2"), w, 500)
            py2 = self._to_pixel(params.get("y2"), h, 250)
            print(f"ADB swipe px=({px1},{py1})->({px2},{py2}) on {w}x{h}")
            self.run_adb(["shell", "input", "swipe", str(px1), str(py1), str(px2), str(py2), "300"])
        elif action == "text":
            safe_text = str(params.get("text", "")).replace(" ", "%s").replace("'", "")
            self.run_adb(["shell", "input", "text", safe_text])
        elif action == "key":
            self.run_adb(["shell", "input", "keyevent", str(params.get("keycode", 4))])

    def query_gemini(self, image_path: Path, step: int, visited: List[str]) -> Dict[str, Any]:
        if not self.client:
            return {
                "screen_name": "error_no_client",
                "bugs_found": ["Gemini client not initialized (check GEMINI_API_KEY)"],
                "observation": "No Gemini client available",
                "action": "finish",
                "params": {}
            }

        if not image_path.exists() or image_path.stat().st_size == 0:
            return {"screen_name": "blank", "bugs_found": ["Screenshot missing"], "observation": "Blank", "action": "finish", "params": {}}

        with open(image_path, "rb") as f:
            img_bytes = f.read()

        visited_txt = ", ".join(visited[-8:]) if visited else "none"
        prompt_text = (
            f"Persona: {self.persona}. Step: {step}. "
            f"Already captured screens: [{visited_txt}]. "
            "Evaluate visual UI and decide next action."
        )
        b64_img = base64.b64encode(img_bytes).decode("ascii")
        last_error = ""

        # Provider 1: Groq Vision (rotasi multi-key)
        if self.groq_keys:
            groq_models = [
                "meta-llama/llama-4-scout-17b-16e-instruct",
                "meta-llama/llama-4-maverick-17b-128e-instruct",
            ]
            for offset in range(len(self.groq_keys)):
                idx = (self.groq_idx + offset) % len(self.groq_keys)
                key = self.groq_keys[idx]
                for g_model in groq_models:
                    try:
                        res = _call_openai_vision(
                            "https://api.groq.com/openai/v1/chat/completions",
                            key, g_model, b64_img, self.system_prompt, prompt_text,
                        )
                        self.groq_idx = (idx + 1) % len(self.groq_keys)
                        return res
                    except Exception as e:
                        last_error = f"Groq[{idx}] {g_model}: {e}"
                        print(last_error)

        # Provider 2: OpenRouter Vision (rotasi multi-key)
        if self.openrouter_keys:
            or_models = [
                "google/gemini-2.5-flash",
                "google/gemini-2.0-flash-001",
                "qwen/qwen2.5-vl-72b-instruct:free",
                "meta-llama/llama-3.2-11b-vision-instruct:free",
            ]
            or_headers = {"HTTP-Referer": "https://portal.teknoindo.net", "X-Title": "EdTeknoGuard-MobileQA"}
            for offset in range(len(self.openrouter_keys)):
                idx = (self.openrouter_idx + offset) % len(self.openrouter_keys)
                key = self.openrouter_keys[idx]
                for or_model in or_models:
                    try:
                        res = _call_openai_vision(
                            "https://openrouter.ai/api/v1/chat/completions",
                            key, or_model, b64_img, self.system_prompt, prompt_text,
                            extra_headers=or_headers,
                        )
                        self.openrouter_idx = (idx + 1) % len(self.openrouter_keys)
                        return res
                    except Exception as e:
                        last_error = f"OpenRouter[{idx}] {or_model}: {e}"
                        print(last_error)

        if not self.client:
            return {
                "screen_name": "api_error",
                "bugs_found": [f"All vision providers failed: {last_error}"],
                "observation": f"API Error: {last_error}",
                "action": "finish",
                "params": {}
            }

        # Provider 3: Gemini API fallback
        candidate_models = (
            [self.resolved_model]
            if self.resolved_model
            else ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-3.1-flash-lite"]
        )
        excluded_keywords = ("image", "tts", "audio", "live", "embedding")

        def _try_model(m_name: str):
            backoffs = [15, 30]
            for attempt in range(3):
                try:
                    response = self.client.models.generate_content(
                        model=m_name,
                        contents=[
                            types.Part.from_bytes(data=img_bytes, mime_type="image/png"),
                            prompt_text,
                        ],
                        config=types.GenerateContentConfig(
                            system_instruction=self.system_prompt,
                            response_mime_type="application/json",
                            temperature=0.2,
                        ),
                    )
                    return json.loads(response.text)
                except Exception as exc:
                    err_str = str(exc)
                    is_429 = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str
                    is_503 = "503" in err_str or "UNAVAILABLE" in err_str
                    # Zero-quota models (e.g. limit: 0) won't recover on retry
                    if is_429 and "limit: 0" in err_str:
                        raise
                    if attempt < 2 and (is_429 or is_503):
                        wait_s = 10 if is_503 else backoffs[attempt]
                        m_delay = re.search(r"retryDelay['\"]?\s*:\s*['\"]?(\d+)s", err_str)
                        if is_429 and m_delay:
                            wait_s = min(max(int(m_delay.group(1)) + 2, 10), 35)
                        print(f"Model {m_name} transient error (attempt {attempt + 1}), retrying in {wait_s}s...")
                        time.sleep(wait_s)
                        continue
                    raise

        for model_name in candidate_models:
            try:
                res = _try_model(model_name)
                self.resolved_model = model_name
                return res
            except Exception as e:
                last_error = str(e)
                print(f"Model {model_name} attempt failed: {last_error}")

        # Auto-discovery fallback if preset models return 404 / NOT_FOUND / zero quota
        if any(tok in last_error for tok in ("404", "NOT_FOUND", "limit: 0")):
            try:
                discovered = []
                for m in self.client.models.list():
                    m_name = str(getattr(m, "name", "") or "").replace("models/", "")
                    actions = getattr(m, "supported_actions", None) or []
                    supports_gen = (not actions) or any("generateContent" in str(a) for a in actions)
                    is_excluded = any(kw in m_name.lower() for kw in excluded_keywords)
                    if supports_gen and not is_excluded and "gemini" in m_name and "flash" in m_name and m_name not in candidate_models:
                        discovered.append(m_name)
                for m_name in discovered[:4]:
                    try:
                        print(f"Trying auto-discovered model: {m_name}")
                        res = _try_model(m_name)
                        self.resolved_model = m_name
                        return res
                    except Exception as e2:
                        last_error = str(e2)
                        print(f"Discovered model {m_name} failed: {last_error}")
            except Exception as list_err:
                print(f"Model auto-discovery failed: {list_err}")

        return {
            "screen_name": "api_error",
            "bugs_found": [f"Gemini API request failed: {last_error}"],
            "observation": f"API Error: {last_error}",
            "action": "finish",
            "params": {}
        }

    def run_test(self, package: str, max_steps: int = 18) -> Dict[str, Any]:
        report = {
            "persona": self.persona,
            "package": package,
            "scenario": self.scenario,
            "steps": [],
            "all_bugs": [],
            "status": "PASS"
        }
        report_file = self.output_dir / "report.json"
        with open(report_file, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)

        self.run_adb(["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"])
        time.sleep(8)

        visited_screens: List[str] = []
        for step in range(1, max_steps + 1):
            shot = self.capture_screenshot(step)
            screen_size = get_png_size(shot)
            decision = self.query_gemini(shot, step, visited_screens)

            slug = sanitize_slug(decision.get("screen_name", "screen"))
            visited_screens.append(slug)
            named_shot = self.output_dir / f"step_{step:02d}_{slug}.png"
            if shot.exists() and shot != named_shot:
                shot.replace(named_shot)
                shot = named_shot

            bugs = decision.get("bugs_found", [])
            if bugs:
                report["all_bugs"].extend(bugs)
                report["status"] = "FAIL (Issues Found)"

            report["steps"].append({
                "step": step,
                "screen_name": slug,
                "screenshot": shot.name,
                "observation": decision.get("observation", ""),
                "bugs": bugs,
                "action": decision.get("action", "finish"),
                "reason": decision.get("reason", "")
            })

            action = decision.get("action", "finish")
            if action == "finish" or step == max_steps:
                break

            self.execute_action(action, decision.get("params", {}), screen_size=screen_size)
            time.sleep(5.0)

        with open(report_file, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)

        return report


def main():
    parser = argparse.ArgumentParser(description="Gemini Mobile Agent Tester")
    parser.add_argument("--package", default="com.edtekno.guard", help="Target Android package name")
    parser.add_argument("--persona", default="standard", help="Persona name")
    parser.add_argument("--output-dir", default="test_results", help="Directory for reports and screenshots")
    parser.add_argument("--steps", type=int, default=18, help="Maximum exploration steps")
    parser.add_argument("--scenario", default="mytekno_full_menu", choices=["mytekno_full_menu", "free_explore"], help="QA scenario mode")
    parser.add_argument("--username", default="", help="Test account username / WhatsApp")
    parser.add_argument("--password", default="", help="Test account password")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    groq_keys = _parse_keys("GROQ_API_KEYS", "GROQ_API_KEY")
    openrouter_keys = _parse_keys("OPENROUTER_API_KEYS", "OPENROUTER_API_KEY")
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not api_key and not groq_keys and not openrouter_keys:
        print("WARNING: No vision API key (GROQ_API_KEYS, OPENROUTER_API_KEYS, GEMINI_API_KEY) is set!")
        report = {
            "persona": args.persona,
            "package": args.package,
            "steps": [],
            "all_bugs": ["No vision API key is set in GitHub Secrets."],
            "status": "SKIPPED (Missing Vision API Keys in GitHub Secrets)"
        }
        with open(out_dir / "report.json", "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        print("Diagnostic report saved. Exiting gracefully.")
        return

    tester = GeminiAgentTester(
        api_key=api_key,
        output_dir=out_dir,
        persona=args.persona,
        scenario=args.scenario,
        username=args.username,
        password=args.password,
        groq_keys=groq_keys,
        openrouter_keys=openrouter_keys,
    )
    results = tester.run_test(package=args.package, max_steps=args.steps)
    print(f"Test completed for persona {args.persona}: {results['status']}")


if __name__ == "__main__":
    main()
