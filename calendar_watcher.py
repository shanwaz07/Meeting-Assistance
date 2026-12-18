"""
Calendar Watcher — polls Google Calendar or Microsoft Graph for active meetings.

Detects meetings that:
  1. Are happening RIGHT NOW (with 2-hour lookback for in-progress meetings)
  2. Contain a Teams or Zoom meeting link in the body/location

Returns meeting metadata so the recorder knows when to start/stop.
"""

import json
import re
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class Meeting:
    """Represents a detected calendar meeting."""
    id: str
    title: str
    start: datetime
    end: datetime
    platform: str  # "teams" | "zoom" | "unknown"
    meeting_url: str = ""
    attendees: list[str] = field(default_factory=list)
    organizer: str = ""

    @property
    def is_active(self) -> bool:
        now = datetime.now(timezone.utc)
        return self.start <= now <= self.end

    @property
    def minutes_until_end(self) -> float:
        now = datetime.now(timezone.utc)
        return (self.end - now).total_seconds() / 60


def detect_platform(text: str) -> tuple[str, str]:
    """Detect meeting platform from text. Returns (platform, url)."""
    from config import config

    teams_match = re.search(config.TEAMS_PATTERN, text)
    if teams_match:
        return "teams", teams_match.group(0)

    zoom_match = re.search(config.ZOOM_PATTERN, text)
    if zoom_match:
        return "zoom", zoom_match.group(0)

    return "unknown", ""


class GoogleCalendarWatcher:
    """Watches Google Calendar for active meetings."""

    SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]

    def __init__(self):
        self._creds = None
        self.service = None
        self._authenticate()

    def _authenticate(self):
        """Set up Google Calendar API client."""
        import os
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build

        if os.path.exists("token.json"):
            self._creds = Credentials.from_authorized_user_file("token.json", self.SCOPES)

        if not self._creds or not self._creds.valid:
            refreshed = False
            if self._creds and self._creds.expired and self._creds.refresh_token:
                try:
                    self._creds.refresh(Request())
                    refreshed = True
                except Exception as e:
                    # Expired/revoked refresh token (e.g. OAuth app in "Testing"
                    # mode: tokens die after 7 days). Fall through to the
                    # interactive flow instead of crashing at startup.
                    logger.warning(f"Google token refresh failed ({e}); starting interactive re-auth")
            if not refreshed:
                logger.info("Opening browser for Google sign-in (interactive; requires a visible session)")
                flow = InstalledAppFlow.from_client_secrets_file(
                    "credentials.json", self.SCOPES
                )
                self._creds = flow.run_local_server(port=0)
            with open("token.json", "w") as token:
                token.write(self._creds.to_json())

        self.service = build("calendar", "v3", credentials=self._creds)
        logger.info("Google Calendar authenticated successfully")

    def _refresh_credentials(self):
        """Refresh Google credentials if expired. Tolerates transient network errors."""
        if self._creds and not self._creds.valid:
            from google.auth.transport.requests import Request
            from googleapiclient.discovery import build

            try:
                if self._creds.expired and self._creds.refresh_token:
                    self._creds.refresh(Request())
                    with open("token.json", "w") as token:
                        token.write(self._creds.to_json())
                    self.service = build("calendar", "v3", credentials=self._creds)
                    logger.info("Google Calendar token refreshed")
                else:
                    logger.warning("Google credentials expired and no refresh token — re-authenticating")
                    self._authenticate()
            except Exception as e:
                logger.warning(f"Token refresh failed (will retry next poll): {e}")

    def get_active_meetings(self) -> list[Meeting]:
        """Fetch meetings happening right now."""
        self._refresh_credentials()

        now = datetime.now(timezone.utc)
        # Look back 2 hours to catch meetings already in progress
        time_min = (now - timedelta(hours=2)).isoformat()
        time_max = (now + timedelta(minutes=5)).isoformat()

        try:
            events_result = (
                self.service.events()
                .list(
                    calendarId="primary",
                    timeMin=time_min,
                    timeMax=time_max,
                    singleEvents=True,
                    orderBy="startTime",
                )
                .execute()
            )
        except Exception as e:
            logger.error(f"Failed to fetch Google Calendar events: {e}")
            return []

        meetings = []
        for event in events_result.get("items", []):
            # Combine location + description to search for meeting links
            searchable = " ".join(
                filter(None, [
                    event.get("location", ""),
                    event.get("description", ""),
                    event.get("hangoutLink", ""),
                ])
            )

            platform, url = detect_platform(searchable)
            if platform == "unknown":
                continue  # Skip non-meeting events

            # Skip all-day events (date only, no dateTime): they have no
            # timezone and would crash the aware/naive datetime comparison
            # in Meeting.is_active.
            if "dateTime" not in event["start"] or "dateTime" not in event["end"]:
                continue

            start = datetime.fromisoformat(event["start"]["dateTime"])
            end = datetime.fromisoformat(event["end"]["dateTime"])

            attendees = [
                a.get("email", "")
                for a in event.get("attendees", [])
                if not a.get("self", False)
            ]

            meetings.append(
                Meeting(
                    id=event["id"],
                    title=event.get("summary", "Untitled Meeting"),
                    start=start,
                    end=end,
                    platform=platform,
                    meeting_url=url,
                    attendees=attendees,
                    organizer=event.get("organizer", {}).get("email", ""),
                )
            )

        return [m for m in meetings if m.is_active]


class MicrosoftCalendarWatcher:
    """Watches Outlook/Teams calendar via Microsoft Graph API."""

    CACHE_PATH = Path(__file__).absolute().parent / "ms_token_cache.json"

    def __init__(self, on_device_code=None):
        self.access_token = None
        # Called with (verification_uri, user_code) when interactive sign-in
        # is needed — lets GUI hosts (the pet) show the code; stdout has it too.
        self.on_device_code = on_device_code
        self._authenticate()

    def _save_cache(self):
        if self._cache.has_state_changed:
            self.CACHE_PATH.write_text(self._cache.serialize())

    def _authenticate(self):
        """Authenticate with Microsoft Graph using MSAL."""
        from msal import PublicClientApplication, SerializableTokenCache
        from config import config

        # Persist the token cache: without it every process restart forces a
        # new device-code sign-in (MSAL's default cache is memory-only).
        self._cache = SerializableTokenCache()
        if self.CACHE_PATH.exists():
            try:
                self._cache.deserialize(self.CACHE_PATH.read_text())
            except Exception:
                logger.warning("MS token cache unreadable; starting fresh")

        self.app = PublicClientApplication(
            config.MS_CLIENT_ID,
            authority=f"https://login.microsoftonline.com/{config.MS_TENANT_ID}",
            token_cache=self._cache,
        )

        scopes = ["Calendars.Read"]

        # Try to get token from cache first
        accounts = self.app.get_accounts()
        if accounts:
            result = self.app.acquire_token_silent(scopes, account=accounts[0])
            if result and "access_token" in result:
                self.access_token = result["access_token"]
                logger.info("Microsoft Graph: using cached token")
                self._save_cache()
                return

        # Interactive login
        flow = self.app.initiate_device_flow(scopes=scopes)
        if "user_code" not in flow:
            raise Exception(f"Failed to create device flow: {flow}")

        print(f"\n{'='*50}")
        print(f"To sign in, visit: {flow['verification_uri']}")
        print(f"Enter code: {flow['user_code']}")
        print(f"{'='*50}\n")
        logger.info(f"Microsoft sign-in: visit {flow['verification_uri']}, "
                    f"code {flow['user_code']}")
        if self.on_device_code:
            self.on_device_code(flow["verification_uri"], flow["user_code"])

        result = self.app.acquire_token_by_device_flow(flow)
        if "access_token" in result:
            self.access_token = result["access_token"]
            self._save_cache()
            logger.info("Microsoft Graph authenticated successfully")
        else:
            raise Exception(f"Auth failed: {result.get('error_description', 'Unknown')}")

    def _refresh_token(self):
        """Refresh the access token if needed."""
        accounts = self.app.get_accounts()
        if accounts:
            result = self.app.acquire_token_silent(
                ["Calendars.Read"], account=accounts[0]
            )
            if result and "access_token" in result:
                self.access_token = result["access_token"]
                self._save_cache()
                return

        # Silent refresh failed — re-authenticate interactively
        logger.warning("Microsoft token expired, re-authenticating...")
        self._authenticate()

    def get_active_meetings(self) -> list[Meeting]:
        """Fetch meetings happening right now from Microsoft Graph."""
        import requests

        self._refresh_token()

        now = datetime.now(timezone.utc)
        # Look back 2 hours to catch meetings already in progress when the
        # agent starts (parity with the Google watcher).
        time_min = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
        time_max = (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")

        url = "https://graph.microsoft.com/v1.0/me/calendarview"
        headers = {"Authorization": f"Bearer {self.access_token}"}
        params = {
            "startDateTime": time_min,
            "endDateTime": time_max,
            "$select": "subject,start,end,location,body,attendees,organizer,onlineMeeting",
            "$orderby": "start/dateTime",
            "$top": 50,
        }

        events = []
        try:
            while url:
                response = requests.get(url, headers=headers, params=params,
                                        timeout=(10, 30))
                response.raise_for_status()
                data = response.json()
                events.extend(data.get("value", []))
                url = data.get("@odata.nextLink")
                params = None  # nextLink carries the full query string
        except Exception as e:
            logger.error(f"Failed to fetch Microsoft Calendar events: {e}")
            return []

        meetings = []
        for event in events:
            # Check for online meeting link
            searchable = " ".join(
                filter(None, [
                    event.get("location", {}).get("displayName", ""),
                    event.get("body", {}).get("content", ""),
                    (event.get("onlineMeeting") or {}).get("joinUrl", ""),
                ])
            )

            platform, url = detect_platform(searchable)

            # If there's an onlineMeeting joinUrl, it's likely Teams
            online_meeting = event.get("onlineMeeting")
            if online_meeting and online_meeting.get("joinUrl"):
                if platform == "unknown":
                    platform = "teams"
                    url = online_meeting["joinUrl"]

            if platform == "unknown":
                continue

            start = datetime.fromisoformat(
                event["start"]["dateTime"].replace("Z", "+00:00")
            )
            end = datetime.fromisoformat(
                event["end"]["dateTime"].replace("Z", "+00:00")
            )

            attendees = [
                a.get("emailAddress", {}).get("address", "")
                for a in event.get("attendees", [])
            ]

            meetings.append(
                Meeting(
                    id=event.get("id", ""),
                    title=event.get("subject", "Untitled Meeting"),
                    start=start,
                    end=end,
                    platform=platform,
                    meeting_url=url,
                    attendees=attendees,
                    organizer=event.get("organizer", {})
                    .get("emailAddress", {})
                    .get("address", ""),
                )
            )

        return [m for m in meetings if m.is_active]


class BrowserCacheCalendarWatcher:
    """Reads meetings from calendar_cache.json — written by a browser-side
    sync (Claude in Chrome scraping Outlook web), no Graph API, no admin
    consent, no auth. The cache file is Drive-synced, so one machine's sync
    serves both. Stale caches (file older than MAX_AGE_HOURS) are ignored
    rather than trusted."""

    MAX_AGE_HOURS = 26  # a day of missed syncs + slack

    def __init__(self, cache_path=None):
        from config import PROJECT_DIR
        self.cache_path = Path(cache_path or PROJECT_DIR / "calendar_cache.json")
        logger.info(f"Browser-cache calendar watcher: {self.cache_path}")

    def get_active_meetings(self) -> list[Meeting]:
        try:
            age = time.time() - self.cache_path.stat().st_mtime
            if age > self.MAX_AGE_HOURS * 3600:
                logger.warning("calendar_cache.json is stale; ignoring")
                return []
            events = json.loads(self.cache_path.read_text())["events"]
        except FileNotFoundError:
            return []
        except Exception as e:
            logger.warning(f"calendar_cache.json unreadable: {e}")
            return []
        out = []
        for ev in events:
            try:
                # Status blocks aren't meetings: OOO / all-day entries would
                # otherwise raise a join prompt (real case: "Out of Office -
                # <name> (Comp Off)" prompting at 1 PM).
                title = (ev.get("title") or "").lower()
                if "out of office" in title or title.startswith("ooo"):
                    continue
                dur_h = (datetime.fromisoformat(ev["end"])
                         - datetime.fromisoformat(ev["start"])).total_seconds() / 3600
                if dur_h >= 8:  # all-day-ish block, not a call
                    continue
                platform, url = detect_platform(
                    f"{ev.get('join_url', '')} {ev.get('body', '')}")
                m = Meeting(
                    id=ev["id"],
                    title=ev.get("title", "Untitled meeting"),
                    start=datetime.fromisoformat(ev["start"]),
                    end=datetime.fromisoformat(ev["end"]),
                    platform=platform if url else "teams",
                    meeting_url=url or ev.get("join_url", ""),
                    attendees=ev.get("attendees", []),
                    organizer=ev.get("organizer", ""),
                )
            except (KeyError, ValueError) as e:
                logger.warning(f"Skipping malformed cached event: {e}")
                continue
            if m.is_active:
                out.append(m)
        return out


def create_watcher(on_device_code=None):
    """Factory: create the right calendar watcher based on config.

    on_device_code: optional (verification_uri, user_code) callback for GUI
    hosts; used by the Microsoft device-flow sign-in, ignored by Google.
    """
    from config import config

    if config.CALENDAR_PROVIDER == "google":
        return GoogleCalendarWatcher()
    elif config.CALENDAR_PROVIDER == "microsoft":
        return MicrosoftCalendarWatcher(on_device_code=on_device_code)
    elif config.CALENDAR_PROVIDER == "browser":
        return BrowserCacheCalendarWatcher()
    else:
        raise ValueError(f"Unknown calendar provider: {config.CALENDAR_PROVIDER}")
