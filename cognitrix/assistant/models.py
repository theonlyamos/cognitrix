"""Every table the proactive assistant, dream mode and the chat review add (created at startup in config.py)."""
from cognitrix.assistant.brief import MODELS as BRIEF_MODELS
from cognitrix.assistant.contacts import MODELS as CONTACT_MODELS
from cognitrix.assistant.followups import MODELS as FOLLOWUP_MODELS
from cognitrix.assistant.mail import MODELS as MAIL_MODELS
from cognitrix.assistant.proactivity import MODELS as PROACTIVITY_MODELS
from cognitrix.memory.dream import MODELS as DREAM_MODELS
from cognitrix.memory.notion_backup import MODELS as NOTION_BACKUP_MODELS
from cognitrix.memory.review import MODELS as REVIEW_MODELS
from cognitrix.models.memory import MemoryChange, MemoryProfile
from cognitrix.skills.notion_backup import MODELS as NOTION_SKILLS_BACKUP_MODELS

MODELS = (
    *PROACTIVITY_MODELS,
    *FOLLOWUP_MODELS,
    *BRIEF_MODELS,
    *MAIL_MODELS,
    *CONTACT_MODELS,
    *DREAM_MODELS,
    *REVIEW_MODELS,
    *NOTION_BACKUP_MODELS,
    *NOTION_SKILLS_BACKUP_MODELS,
    MemoryChange,
    MemoryProfile,
)
