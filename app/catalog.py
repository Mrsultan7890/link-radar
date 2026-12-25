PLATFORMS = {
    "telegram": "Telegram",
    "whatsapp": "WhatsApp",
    "discord": "Discord",
    "signal": "Signal",
}

KINDS = {
    "group": "Group",
    "channel": "Channel",
    "bot": "Bot",
    "server": "Server",
    "community": "Community",
}

CATEGORIES = {
    "technology": "Technology",
    "education": "Education",
    "entertainment": "Entertainment",
    "gaming": "Gaming",
    "news": "News",
    "business": "Business",
    "jobs": "Jobs & careers",
    "finance": "Money & finance",
    "health": "Health & wellness",
    "hobbies": "Hobbies",
    "lifestyle": "Lifestyle",
    "travel": "Travel",
    "local": "Local communities",
    "language": "Language learning",
    "parenting": "Family & parenting",
    "support": "Peer support",
    "bots-tools": "Bots & tools",
    "adult": "Adult (18+)",
    "other": "Other",
}

DEFAULT_CHECKS = {
    "platform_link_format": False,
    "link_reachable": False,
    "title_matches": False,
    "description_appropriate": False,
    "category_correct": False,
    "adult_label_correct": False,
    "spam_and_scam_review": False,
}

VERIFICATION_LABELS = {
    "platform_link_format": "Platform link format",
    "link_reachable": "Admin confirmed link opens",
    "title_matches": "Title matches destination",
    "description_appropriate": "Description is appropriate",
    "category_correct": "Category and language checked",
    "adult_label_correct": "18+ label checked",
    "spam_and_scam_review": "No obvious spam or scam",
}

PLATFORM_HOSTS = {
    "telegram": frozenset({"t.me", "telegram.me"}),
    "whatsapp": frozenset(
        {"chat.whatsapp.com", "whatsapp.com", "www.whatsapp.com", "wa.me"}
    ),
    "discord": frozenset({"discord.gg", "discord.com", "www.discord.com"}),
    "signal": frozenset({"signal.group", "signal.me"}),
}
