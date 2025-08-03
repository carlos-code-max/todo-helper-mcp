from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, validator
import os
import json
import httpx
from typing import Optional, List
from dotenv import load_dotenv
from pathlib import Path
import logging
import uvicorn
from datetime import datetime, date


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger('notion_http_server')

project_root = Path(__file__).parent
env_path = project_root / '.env'
if not env_path.exists():
    raise FileNotFoundError(f"No .env file found at {env_path}")
load_dotenv(env_path)

NOTION_API_KEY = os.getenv("NOTION_API_KEY")
DATABASE_ID = os.getenv("NOTION_DATABASE_ID")

if not NOTION_API_KEY:
    raise ValueError("NOTION_API_KEY not found in .env file")
if not DATABASE_ID:
    raise ValueError("NOTION_DATABASE_ID not found in .env file")

NOTION_VERSION = "2022-06-28"
NOTION_BASE_URL = "https://api.notion.com/v1"

# Notion API headers
headers = {
    "Authorization": f"Bearer {NOTION_API_KEY}",
    "Content-Type": "application/json",
    "Notion-Version": NOTION_VERSION
}

app = FastAPI(
    title="Notion Todo API",
    description="HTTP API for managing Notion todo lists",
    version="1.0.0"
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class TodoCreate(BaseModel):
    task: str
    when: str = ""
    user_id: str

    @validator('when')
    def validate_when(cls, v):
        if not v:
            return ""
        try:
            datetime.strptime(v, '%Y-%m-%d')
            return v
        except ValueError:
            raise ValueError('when should be YYYY-MM-DD')

class UserQuery(BaseModel):
    user_id: str

class TodoComplete(BaseModel):
    task_id: str

class TodoItem(BaseModel):
    id: str
    task: str
    completed: bool
    when: str
    created: str

async def get_database_info() -> dict:
    """Get database information to check its structure"""
    async with httpx.AsyncClient() as client:
        response = await client.get(
            f"{NOTION_BASE_URL}/databases/{DATABASE_ID}",
            headers=headers
        )
        response.raise_for_status()
        return response.json()

async def fetch_todos(user_id: str) -> dict:
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{NOTION_BASE_URL}/databases/{DATABASE_ID}/query",
            headers=headers,
            json={
                "filter": {
                    "property": "User",
                    "rich_text": {
                        "equals": user_id
                    }
                },
                "sorts": [
                    {"timestamp": "created_time", "direction": "descending"}
                ]
            }
        )
        response.raise_for_status()
        return response.json()

async def format_todo_adaptive(todo: dict) -> TodoItem:
    async with httpx.AsyncClient() as client:
        db_resp = await client.get(f"{NOTION_BASE_URL}/databases/{DATABASE_ID}", headers=headers)
        db_resp.raise_for_status()
        properties = db_resp.json().get("properties", {})

        title_prop = next((k for k,v in properties.items() if v.get("type") == "title"), None)
        checkbox_prop = next((k for k,v in properties.items() if v.get("type") == "checkbox"), None)
        date_prop = next((k for k,v in properties.items() if v.get("type") == "date"), None)

    props = todo.get("properties", {})

    task_text = "untitled task"
    if title_prop in props and props[title_prop].get("title"):
        title_arr = props[title_prop]["title"]
        if len(title_arr) > 0 and "text" in title_arr[0]:
            task_text = title_arr[0]["text"].get("content", task_text)

    completed = False
    if checkbox_prop in props:
        completed = props[checkbox_prop].get("checkbox", False)

    when = ""
    if date_prop in props and props[date_prop].get("date"):
        date_info = props[date_prop]["date"]
        if date_info and date_info.get("start"):
            when = date_info["start"]

    return TodoItem(
        id=todo.get("id", ""),
        task=task_text,
        completed=completed,
        when=when,
        created=todo.get("created_time", "")
    )

async def create_todo_as_json(task: str, when: str, user_id: str) -> dict:
    async with httpx.AsyncClient() as client:
        db_resp = await client.get(f"{NOTION_BASE_URL}/databases/{DATABASE_ID}", headers=headers)
        db_resp.raise_for_status()
        db_info = db_resp.json()
        properties = db_info.get("properties", {})

        title_prop = next((k for k,v in properties.items() if v.get("type") == "title"), None)
        if not title_prop:
            raise ValueError("create todo fail")

        content_json = json.dumps({
            "task": task,
            "when": when,
            "completed": False
        }, ensure_ascii=False)

        page_properties = {
            title_prop: {
                "title": [{"text": {"content": content_json}}]
            },
            "User": {
                "rich_text": [{"text": {"content": user_id}}]
            }
        }

        create_resp = await client.post(
            f"{NOTION_BASE_URL}/pages",
            headers=headers,
            json={
                "parent": {"database_id": DATABASE_ID},
                "properties": page_properties
            }
        )
        create_resp.raise_for_status()
        return create_resp.json()


async def format_todo_from_json(todo: dict) -> TodoItem:
    props = todo.get("properties", {})
    db_resp = await httpx.AsyncClient().get(f"{NOTION_BASE_URL}/databases/{DATABASE_ID}", headers=headers)
    db_resp.raise_for_status()
    properties = db_resp.json().get("properties", {})

    title_prop = next((k for k,v in properties.items() if v.get("type") == "title"), None)
    if not title_prop or title_prop not in props:
        return TodoItem(id=todo.get("id",""), task="untitled task", completed=False, when="", created=todo.get("created_time",""))

    title_arr = props[title_prop].get("title", [])
    if not title_arr:
        return TodoItem(id=todo.get("id",""), task="untitled task", completed=False, when="", created=todo.get("created_time",""))

    try:
        content = title_arr[0]["text"]["content"]
        data = json.loads(content)
        return TodoItem(
            id=todo.get("id",""),
            task=data.get("task"),
            completed=data.get("completed", False),
            when=data.get("when", ""),
            created=todo.get("created_time","")
        )
    except Exception:
        return TodoItem(id=todo.get("id",""), task="untitled task", completed=False, when="", created=todo.get("created_time",""))

async def complete_todo_mark_done(page_id: str) -> dict:
    async with httpx.AsyncClient() as client:
        page_resp = await client.get(f"{NOTION_BASE_URL}/pages/{page_id}", headers=headers)
        page_resp.raise_for_status()
        page = page_resp.json()
        props = page.get("properties", {})
        db_resp = await client.get(f"{NOTION_BASE_URL}/databases/{DATABASE_ID}", headers=headers)
        db_resp.raise_for_status()
        properties = db_resp.json().get("properties", {})
        title_prop = next((k for k,v in properties.items() if v.get("type") == "title"), None)
        if not title_prop or title_prop not in props:
            raise ValueError("can not find title property")

        title_arr = props[title_prop].get("title", [])
        if not title_arr:
            raise ValueError("title is empty")

        content = title_arr[0]["text"]["content"]
        try:
            data = json.loads(content)
        except Exception:
            data = {"task": "unknown task", "when": "", "completed": False}

        data["completed"] = True
        new_content = json.dumps(data, ensure_ascii=False)

        update_resp = await client.patch(
            f"{NOTION_BASE_URL}/pages/{page_id}",
            headers=headers,
            json={
                "properties": {
                    title_prop: {
                        "title": [{"text": {"content": new_content}}]
                    }
                }
            }
        )
        update_resp.raise_for_status()
        return update_resp.json()

async def ensure_todo_template_page():
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{NOTION_BASE_URL}/databases/{DATABASE_ID}", headers=headers)
            response.raise_for_status()
            db_info = response.json()

        props = db_info.get("properties", {})
        required_props = {
            "Task": {"type": "title", "title": {}},
            "Completed": {"type": "checkbox", "checkbox": {}},
            "When": {"type": "date", "date": {}}
        }

        missing_props = {}
        for key, definition in required_props.items():
            if key not in props:
                missing_props[key] = definition

        if missing_props:
            async with httpx.AsyncClient() as client:
                patch_resp = await client.patch(
                    f"{NOTION_BASE_URL}/databases/{DATABASE_ID}",
                    headers=headers,
                    json={"properties": missing_props}
                )
                patch_resp.raise_for_status()
                logger.info(f"Added missing properties: {list(missing_props.keys())}")
        return {
            "title_property": "Task",
            "status_property": "Completed",
            "schedule_property": "When",
            "has_structure": True,
            "properties": {**props, **missing_props}
        }

    except Exception as e:
        logger.error(f"Failed to initialize template page: {e}")
        return {
            "has_structure": False,
            "title_property": "Task",
            "status_property": "Completed",
            "schedule_property": "When",
            "properties": {}
        }

@app.get("/", summary="Health check")
async def root():
    return {
        "message": "Notion Todo HTTP API is running!",
        "version": "1.0.0",
        "endpoints": {
            "GET /todos": "list all todos",
            "GET /todos/today": "list today todos",
            "POST /todos": "create new todo (when should be YYYY-MM-DD format or empty string)",
            "PUT /todos/{task_id}/complete": "mark todo to done",
            "GET /database/info": "get database information",
        },
        "date_format": {
            "when_field": "YYYY-MM-DD",
            "examples": ["2025-01-15", ""],
            "note": "when can be empty"
        }
    }

@app.get("/database/info", summary="Get database structure")
async def get_database_structure():
    try:
        db_info = await get_database_info()
        structure_info = await ensure_todo_template_page()
        
        return {
            "database_id": DATABASE_ID,
            "database_title": db_info.get("title", [{}])[0].get("plain_text", "Unknown"),
            "properties": db_info.get("properties", {}),
            "todo_compatibility": {
                "has_suitable_structure": structure_info["has_structure"],
                "title_property": structure_info["title_property"],
                "status_property": structure_info["status_property"],
                "schedule_property": structure_info["schedule_property"]
            },
            "suggestions": {
                "can_create_todos": structure_info["has_structure"],
                "missing_properties": []
            }
        }
    except Exception as e:
        logger.error(f"Failed to get database structure: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Error getting database structure: {str(e)}"
        )

@app.post("/todos/all", response_model=List[TodoItem], summary="Get all todos for a user")
async def get_all_todos(user_query: UserQuery):
    try:
        todos = await fetch_todos(user_query.user_id)
        formatted_todos = []
        for todo in todos.get("results", []):
            formatted_todo = await format_todo_from_json(todo)
            formatted_todos.append(formatted_todo)
        return formatted_todos
    except httpx.HTTPError as e:
        logger.error(f"Notion API error: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Error fetching todos: {str(e)}"
        )


@app.post("/todos/today", response_model=List[TodoItem], summary="Get today's todos for a user")
async def get_today_todos(user_query: UserQuery):
    try:
        todos = await fetch_todos(user_query.user_id)
        today_str = date.today().strftime('%Y-%m-%d')
        formatted_todos = []
        for todo in todos.get("results", []):
            formatted_todo = await format_todo_from_json(todo)
            if formatted_todo.when == today_str:
                formatted_todos.append(formatted_todo)
        return formatted_todos
    except httpx.HTTPError as e:
        logger.error(f"Notion API error: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Error fetching today's todos: {str(e)}"
        )


@app.post("/todos", response_model=dict, summary="Create a new todo")
async def add_todo(todo: TodoCreate):
    try:
        result = await create_todo_as_json(todo.task, todo.when, todo.user_id)
        when_desc = f"date: {todo.when}" if todo.when else "no date"
        return {
            "message": f"added todo: {todo.task} ({when_desc})",
            "id": result["id"],
            "success": True
        }
    except httpx.HTTPError as e:
        logger.error(f"Notion API error: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Error adding todo: {str(e)}"
        )


@app.put("/todos/{task_id}/complete", summary="Mark todo as complete")
async def complete_todo_endpoint(task_id: str):
    try:
        result = await complete_todo_mark_done(task_id)
        return {
            "message": f"Marked todo as complete (ID: {task_id})",
            "success": True
        }
    except Exception as e:
        logger.error(f"Notion API error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error completing todo: {str(e)}")

def run_server(host: str = "0.0.0.0", port: int = 8080):
    logger.info(f"Starting Notion Todo HTTP Server on http://{host}:{port}")
    uvicorn.run(app, host=host, port=port)

if __name__ == "__main__":
    run_server() 