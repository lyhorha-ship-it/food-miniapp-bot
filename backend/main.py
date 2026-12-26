import os
import json
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, HTMLResponse
from pydantic import BaseModel
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
import google.generativeai as genai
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

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)

TOKENS_FILE = "user_tokens.json"
SCHEDULES_FILE = "schedules.json"
VIDEOS_DIR = "videos"
os.makedirs(VIDEOS_DIR, exist_ok=True)


# --- Helper Functions សម្រាប់រក្សាទុក Token & Schedule ---
def load_json(path: str) -> dict:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_json(path: str, data: dict):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def save_user_token(user_id: str, platform: str, token_data: dict):
    data = load_json(TOKENS_FILE)
    data.setdefault(user_id, {})[platform] = token_data
    save_json(TOKENS_FILE, data)

def get_user_token(user_id: str, platform: str):
    return load_json(TOKENS_FILE).get(user_id, {}).get(platform)


# --- Models ---
class ScheduleConfig(BaseModel):
    user_id: str
    topic: str
    time: str  # "HH:MM" ឬ "now"
    count: int
    platforms: list[str]


# --- 1. Status API (ពិនិត្យថាបានភ្ជាប់ YT/FB ឬនៅ) ---
@app.get("/api/status/{user_id}")
def get_user_status(user_id: str):
    tokens = load_json(TOKENS_FILE).get(user_id, {})
    schedule = load_json(SCHEDULES_FILE).get(user_id)
    return {
        "youtube_connected": "youtube" in tokens,
        "facebook_connected": "facebook" in tokens,
        "schedule": schedule
    }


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


# --- 4. AI Title & Auto-Post Engine ---
def generate_viral_title(topic: str) -> dict:
    if not GEMINI_API_KEY:
        return {
            "title": f"ញាំ {topic} ឆ្ងាញ់ខ្លាំងណាស់! 🤤",
            "description": f"មុខម្ហូបប្រចាំថ្ងៃ៖ {topic}\n#Shorts #Reels #FoodKH #ញាំអី"
        }
    model = genai.GenerativeModel("gemini-2.5-flash")
    prompt = (
        f"បង្កើតចំណងជើងវីដេអូ YouTube Shorts និង Facebook Reels ជាភាសាខ្មែរ "
        f"ដែលទាក់ទាញ និងពេញនិយម (Viral) អំពីមុខម្ហូប៖ {topic}។ "
        f"ឆ្លើយត្រឹម ២ បន្ទាត់៖ បន្ទាត់ទី១ ជា Title និងបន្ទាត់ទី២ ជា Hashtags ៥។"
    )
    res = model.generate_content(prompt)
    lines = res.text.strip().split("\n", 1)
    title = lines[0].replace("**", "").strip()[:95]
    desc = lines[1].strip() if len(lines) > 1 else "#Shorts #Reels #FoodKH #ញាំអី"
    return {"title": title, "description": desc}

def create_video_placeholder(topic: str, index: int) -> str:
    # កន្លែងភ្ជាប់ FFmpeg / Veo API ឬ AI Video Generator របស់អ្នក
    return os.path.join(VIDEOS_DIR, f"output_food_{index}.mp4")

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
    print(f"⏰ [Auto Job] User {cfg.user_id} | {cfg.count} videos | Topic: {cfg.topic}")
    topics = [t.strip() for t in cfg.topic.split(",") if t.strip()]
    for i in range(cfg.count):
        current_topic = topics[i % len(topics)]
        meta = generate_viral_title(current_topic)
        video_path = create_video_placeholder(current_topic, i + 1)

        if "youtube" in cfg.platforms:
            upload_to_youtube(cfg.user_id, video_path, meta["title"], meta["description"])
        if "facebook" in cfg.platforms:
            upload_to_facebook(cfg.user_id, video_path, f"{meta['title']}\n\n{meta['description']}")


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
    schedules = load_json(SCHEDULES_FILE)
    schedules[cfg.user_id] = cfg.model_dump()
    save_json(SCHEDULES_FILE, schedules)
    return {"status": "ok", "message": f"Scheduled {cfg.count} videos daily at {cfg.time}"}


# --- 6. Generate Now API (បង្កើត & ផុសភ្លាមៗ) ---
@app.post("/api/generate-now")
def generate_now(cfg: ScheduleConfig, background_tasks: BackgroundTasks):
    background_tasks.add_task(run_auto_job, cfg)
    return {
        "status": "ok",
        "message": f"Started creating {cfg.count} video(s) for '{cfg.topic}'"
    }


@app.get("/")
def root():
    return {"status": "running", "service": "Auto Food Video Mini App Backend"}
