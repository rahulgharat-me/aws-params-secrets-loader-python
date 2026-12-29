PARAMETERS = {
    "app_prefix": "billing",
    "shared": {"db-host": {"name": "db-host", "required": True}},
    "app": {
        "max-retries": {"name": "max-retries", "required": True},
        "timeout": {"name": "timeout", "default": 30},
        "beta": "beta",
    },
}

TYPED = {
    "app_prefix": "billing",
    "app": {"max-retries": {"name": "max-retries", "data_type": "integer"}},
}

SECRETS = {
    "secrets": {"mysql-db": "mysql/app", "stripe": {"name": "stripe", "data_type": "text"}, "gone": "gone"},
}
