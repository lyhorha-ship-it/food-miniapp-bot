import os
import json
import time
import asyncio
import subprocess
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
import google.generativeai as genai
import edge_tts
import imageio_ffmpeg
from PIL import Image, ImageDraw
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials

load_dotenv()

app = FastAPI(title="Auto Food Video Mini App API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

scheduler = BackgroundScheduler()
scheduler.start()

BASE_URL = os.getenv("BASE_URL", "https://food-miniapp-bot.onrender.com").rstrip("/")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)

TOKENS_FILE = "user_tokens.json"
SCHEDULES_FILE = "schedules.json"
VIDEOS_DB_FILE = "videos_db.json"
VIDEOS_DIR = "videos"
os.makedirs(VIDEOS_DIR, exist_ok=True)

# បើកឱ្យ Frontend អាច Play / Download វីដេអូបានផ្ទាល់
app.mount("/videos", StaticFiles(directory=VIDEOS_DIR), name="videos")


# --- Helper Functions ---
def load_json(path: str, default=None):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {} if default is None else default

def save_json(path: str, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def save_user_token(user_id: str, platform: str, token_data: dict):
    data = load_json(TOKENS_FILE, {})
    data.setdefault(user_id, {})[platform] = token_data
    save_json(TOKENS_FILE, data)

def get_user_token(user_id: str, platform: str):
    return load_json(TOKENS_FILE, {}).get(user_id, {}).get(platform)

def add_video_record(record: dict):
    videos = load_json(VIDEOS_DB_FILE, [])
    videos.insert(0, record)
    # រក្សាទុកត្រឹម 30 វីដេអូចុងក្រោយ
    save_json(VIDEOS_DB_FILE, videos[:30])


# --- Models ---
class ScheduleConfig(BaseModel):
    user_id: str
    topic: str
    time: str = "now"
    count: int = 1
    duration_minutes: float = 1.0  # 0.5 ដល់ 30 នាទី
    platforms: list[str] = []


# --- 1. Status & Video List APIs ---
@app.get("/api/status/{user_id}")
def get_user_status(user_id: str):
    tokens = load_json(TOKENS_FILE, {}).get(user_id, {})
    schedule = load_json(SCHEDULES_FILE, {}).get(user_id)
    return {
        "youtube_connected": "youtube" in tokens,
        "facebook_connected": "facebook" in tokens,
        "schedule": schedule
    }

@app.get("/api/videos")
def list_videos():
    return {"videos": load_json(VIDEOS_DB_FILE, [])}


# --- 2. YouTube OAuth ---
@app.get("/auth/youtube")
def auth_youtube(user_id: str):
    client_id = os.getenv("GOOGLE_CLIENT_ID", "")
    redirect_uri = f"{BASE_URL}/auth/youtube/callback"
    scope = "https://www.googleapis.com/auth/youtube.upload"
    url = (
        f"https://accounts.google.com/o/oauth2/v2/auth"
        f"?client_id={client_id}&redirect_uri={redirect_uri}"
        f"&response_type=code&scope={scope}&access_type=offline&prompt=consent&state={user_id}"
    )
    return RedirectResponse(url)

@app.get("/auth/youtube/callback")
def youtube_callback(code: str, state: str):
    token_res = requests.post("https://oauth2.googleapis.com/token", data={
        "code": code,
        "client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
        "client_secret": os.getenv("GOOGLE_CLIENT_SECRET", ""),
        "redirect_uri": f"{BASE_URL}/auth/youtube/callback",
        "grant_type": "authorization_code"
    }).json()
    save_user_token(state, "youtube", token_res)
    return HTMLResponse(
        "<h2 style='font-family:sans-serif;text-align:center;margin-top:40px;'>"
        "✅ ភ្ជាប់ YouTube Shorts ជោគជ័យ!<br>អ្នកអាចបិទផ្ទាំងនេះហើយត្រឡប់ទៅ Telegram វិញបាន។</h2>"
    )


# --- 3. Facebook OAuth ---
@app.get("/auth/facebook")
def auth_facebook(user_id: str):
    app_id = os.getenv("FB_APP_ID", "")
    redirect_uri = f"{BASE_URL}/auth/facebook/callback"
    scope = "pages_show_list,pages_manage_posts,publish_video"
    url = (
        f"https://www.facebook.com/v21.0/dialog/oauth"
        f"?client_id={app_id}&redirect_uri={redirect_uri}&scope={scope}&state={user_id}"
    )
    return RedirectResponse(url)

@app.get("/auth/facebook/callback")
def facebook_callback(code: str, state: str):
    token_res = requests.get("https://graph.facebook.com/v21.0/oauth/access_token", params={
        "client_id": os.getenv("FB_APP_ID", ""),
        "client_secret": os.getenv("FB_APP_SECRET", ""),
        "redirect_uri": f"{BASE_URL}/auth/facebook/callback",
        "code": code
    }).json()

    user_token = token_res.get("access_token")
    if user_token:
        pages_res = requests.get("https://graph.facebook.com/v21.0/me/accounts", params={
            "access_token": user_token
        }).json()
        pages = pages_res.get("data", [])
        if pages:
            token_res["page_id"] = pages[0]["id"]
            token_res["page_access_token"] = pages[0]["access_token"]
            token_res["page_name"] = pages[0].get("name", "Page")

    save_user_token(state, "facebook", token_res)
    return HTMLResponse(
        "<h2 style='font-family:sans-serif;text-align:center;margin-top:40px;'>"
        "✅ ភ្ជាប់ Facebook Reels ជោគជ័យ!<br>អ្នកអាចបិទផ្ទាំងនេះហើយត្រឡប់ទៅ Telegram វិញបាន។</h2>"
    )


# --- 4. AI Script, Title & Real Video Engine (FFmpeg + Edge-TTS) ---
def generate_viral_meta_and_script(topic: str, duration_minutes: float) -> dict:
    fallback_title = f"ញាំ {topic} ឆ្ងាញ់ខ្លាំងណាស់! 🤤"
    fallback_desc = f"មុខម្ហូបប្រចាំថ្ងៃ៖ {topic}\n#Shorts #Reels #FoodKH #ញាំអី"
    fallback_script = (
        f"សួស្តីអ្នកទាំងអស់គ្នា! ថ្ងៃនេះយើងមកមើលមុខម្ហូបដ៏គួរឱ្យចង់ញាំ គឺ {topic}។ "
        f"មើលពណ៌ និងគ្រឿងផ្សំរបស់វាគឺពិតជាទាក់ទាញខ្លាំងណាស់ អ្នកណាៗក៏ស្រក់ទឹកមាត់ដែរ។"
    )
    if not GEMINI_API_KEY:
        return {"title": fallback_title, "description": fallback_desc, "script": fallback_script}

    try:
        model = genai.GenerativeModel("gemini-2.5-flash")
        word_hint = "ខ្លីៗ 40 ពាក្យ" if duration_minutes <= 1 else f"លម្អិតល្មមសម្រាប់វីដេអូប្រវែង {duration_minutes} នាទី"
        prompt = (
            f"អ្នកជាអ្នកផលិតវីដេអូអាហារខ្មែរ។ សូមសរសេរសម្រាប់មុខម្ហូប៖ {topic}។ "
            f"ឆ្លើយជាទម្រង់ JSON តែប៉ុណ្ណោះ៖ "
            f'{{"title": "ចំណងជើងទាក់ទាញ ១ បន្ទាត់", "description": "Hashtags ៥", "script": "ស្គ្រីបនិយាយភាសាខ្មែរ {word_hint} កុំដាក់សញ្ញា * ឬ emoji"}}'
        )
        res = model.generate_content(prompt)
        raw = res.text.strip().replace("```json", "").replace("```", "").strip()
        data = json.loads(raw, strict=False)
        return {
            "title": str(data.get("title", fallback_title))[:95],
            "description": str(data.get("description", fallback_desc)),
            "script": str(data.get("script", fallback_script)),
        }
    except Exception as e:
        print("[Gemini Error]", e)
        return {"title": fallback_title, "description": fallback_desc, "script": fallback_script}


def create_background_image(output_img: str):
    # បង្កើតផ្ទៃខាងក្រោយ 720x1280 (ទំហំ 9:16 សម្រាប់ Shorts/Reels)
    img = Image.new("RGB", (720, 1280), color=(24, 18, 16))
    draw = ImageDraw.Draw(img)
    # ពណ៌ទឹកក្រូច-មាស Gradient ងាយៗ
    for y in range(1280):
        r = min(255, int(25 + (y / 1280) * 180))
        g = min(255, int(18 + (y / 1280) * 80))
        b = min(255, int(16 + (y / 1280) * 20))
        draw.line([(0, y), (720, y)], fill=(r, g, b))
    draw.rounded_rectangle([60, 420, 660, 860], radius=40, fill=(20, 20, 20), outline=(255, 165, 0), width=6)
    img.save(output_img)


def create_real_video(topic: str, script: str, duration_minutes: float, index: int) -> str:
    # កំណត់ប្រវែងអតិបរមា 30 នាទី (1800 វិនាទី)
    duration_minutes = max(0.5, min(30.0, float(duration_minutes)))
    target_seconds = int(duration_minutes * 60)

    timestamp = int(time.time())
    filename = f"food_{timestamp}_{index}.mp4"
    video_path = os.path.join(VIDEOS_DIR, filename)
    audio_path = os.path.join(VIDEOS_DIR, f"temp_{timestamp}_{index}.mp3")
    bg_path = os.path.join(VIDEOS_DIR, f"temp_{timestamp}_{index}.png")

    # ១. បង្កើតរូបភាពផ្ទៃខាងក្រោយ
    create_background_image(bg_path)

    # ២. បង្កើតសំឡេងនិយាយខ្មែរដោយ Edge-TTS
    async def make_tts():
        communicate = edge_tts.Communicate(script, voice="km-KH-PisethNeural")
        await communicate.save(audio_path)

    asyncio.run(make_tts())

    # ៣. ប្រើ FFmpeg ផ្គុំរូបភាព + សំឡេង ទៅជា MP4 តាមនាទីដែលបានជ្រើសរើស
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe, "-y",
        "-loop", "1", "-i", bg_path,
        "-stream_loop", "-1", "-i", audio_path,
        "-t", str(target_seconds),
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
        "-c:a", "aac", "-b:a", "96k",
        "-pix_fmt", "yuv420p",
        "-shortest",
        video_path
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # លុបឯកសារបណ្តោះអាសន្ន
    for tmp in (audio_path, bg_path):
        if os.path.exists(tmp):
            os.remove(tmp)

    return filename, video_path


def upload_to_youtube(user_id: str, video_path: str, title: str, description: str):
    token = get_user_token(user_id, "youtube")
    if not token or not os.path.exists(video_path):
        print(f"[YT Skip] មិនទាន់មាន Token ឬឯកសារវីដេអូ ({video_path})")
        return
    creds = Credentials(
        token=token.get("access_token"),
        refresh_token=token.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.getenv("GOOGLE_CLIENT_ID"),
        client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
    )
    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {"title": f"{title} #Shorts", "description": description, "categoryId": "26"},
        "status": {"privacyStatus": "public"}
    }
    media = MediaFileUpload(video_path, chunksize=-1, resumable=True)
    res = youtube.videos().insert(part="snippet,status", body=body, media_body=media).execute()
    print("[YT Posted] ID:", res.get("id"))


def upload_to_facebook(user_id: str, video_path: str, description: str):
    token = get_user_token(user_id, "facebook")
    if not token or not os.path.exists(video_path):
        print(f"[FB Skip] មិនទាន់មាន Token ឬឯកសារវីដេអូ ({video_path})")
        return
    page_id = token.get("page_id")
    page_token = token.get("page_access_token")
    if not page_id or not page_token:
        print("[FB Skip] រកមិនឃើញ Page ID / Page Token")
        return

    init_url = f"https://graph.facebook.com/v21.0/{page_id}/video_reels"
    init_res = requests.post(init_url, data={"upload_phase": "start", "access_token": page_token}).json()
    video_id = init_res.get("video_id")
    upload_url = init_res.get("upload_url")

    with open(video_path, "rb") as f:
        headers = {
            "Authorization": f"OAuth {page_token}",
            "offset": "0",
            "file_size": str(os.path.getsize(video_path))
        }
        requests.post(upload_url, headers=headers, data=f)

    pub_res = requests.post(init_url, data={
        "access_token": page_token,
        "video_id": video_id,
        "upload_phase": "finish",
        "video_state": "PUBLISHED",
        "description": description
    }).json()
    print("[FB Posted]", pub_res)


def run_auto_job(cfg: ScheduleConfig):
    print(f"⏰ [Auto Job] User {cfg.user_id} | {cfg.count} videos | {cfg.duration_minutes} min | Topic: {cfg.topic}")
    topics = [t.strip() for t in cfg.topic.split(",") if t.strip()]
    for i in range(cfg.count):
        current_topic = topics[i % len(topics)]
        meta = generate_viral_meta_and_script(current_topic, cfg.duration_minutes)

        try:
            filename, video_path = create_real_video(current_topic, meta["script"], cfg.duration_minutes, i + 1)
            video_url = f"{BASE_URL}/videos/{filename}"
            add_video_record({
                "filename": filename,
                "url": video_url,
                "topic": current_topic,
                "title": meta["title"],
                "duration_minutes": cfg.duration_minutes,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
            })
            print(f"✅ [Video Created] {video_url}")

            if "youtube" in cfg.platforms:
                upload_to_youtube(cfg.user_id, video_path, meta["title"], meta["description"])
            if "facebook" in cfg.platforms:
                upload_to_facebook(cfg.user_id, video_path, f"{meta['title']}\n\n{meta['description']}")
        except Exception as e:
            print(f"[Video Error] {e}")


# --- 5. Schedule API ---
@app.post("/api/schedule")
def set_schedule(cfg: ScheduleConfig):
    hour, minute = map(int, cfg.time.split(":"))
    scheduler.add_job(
        run_auto_job,
        CronTrigger(hour=hour, minute=minute, timezone="Asia/Phnom_Penh"),
        args=[cfg],
        id=f"job_{cfg.user_id}",
        replace_existing=True
    )
    schedules = load_json(SCHEDULES_FILE, {})
    schedules[cfg.user_id] = cfg.model_dump()
    save_json(SCHEDULES_FILE, schedules)
    return {"status": "ok", "message": f"Scheduled {cfg.count} videos ({cfg.duration_minutes}m) daily at {cfg.time}"}


# --- 6. Generate Now API ---
@app.post("/api/generate-now")
def generate_now(cfg: ScheduleConfig, background_tasks: BackgroundTasks):
    background_tasks.add_task(run_auto_job, cfg)
    return {
        "status": "ok",
        "message": f"កំពុងបង្កើត {cfg.count} វីដេអូ ({cfg.duration_minutes} នាទី) សម្រាប់ '{cfg.topic}'"
    }


@app.get("/")
def root():
    return {"status": "running", "service": "Auto Food Video Mini App Backend"}
