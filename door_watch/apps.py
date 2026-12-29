from django.apps import AppConfig


class DoorWatchConfig(AppConfig):
    name = "door_watch"
    verbose_name = "Door Alerts"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import worker

        if worker.is_server():
            worker.start()
