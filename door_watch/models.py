"""What the app keeps in /data, so a restart neither re-alerts early nor loses a timer.

All times are UTC; pages show them in the hub's time zone.
"""
import uuid

from django.db import models

COVER = "cover"
CONTACT = "contact"
KINDS = ((COVER, "Garage door"), (CONTACT, "Door sensor"))

FIRST_MIN = (1, 120)
REPEAT_MIN = (5, 120)
DEFAULT_FIRST = 10
DEFAULT_REPEAT = 15

# Phone push for one opening. Only NONE may send; every other state means the
# first push was decided, including ATTEMPTING after a crash mid-send, so a
# restart never sends it twice. A missed push is the accepted risk.
PHONE_NONE = "none"
PHONE_ATTEMPTING = "attempting"
PHONE_ACCEPTED = "accepted"
PHONE_UNKNOWN = "unknown"
PHONE_OFF = "off"
# The opening ended before its queued push went out: not sent.
PHONE_SKIPPED = "skipped"
PHONE_STATES = ((PHONE_NONE, PHONE_NONE), (PHONE_ATTEMPTING, PHONE_ATTEMPTING),
                (PHONE_ACCEPTED, PHONE_ACCEPTED), (PHONE_UNKNOWN, PHONE_UNKNOWN),
                (PHONE_OFF, PHONE_OFF), (PHONE_SKIPPED, PHONE_SKIPPED))

NIGHT_CHIME = "chime"
NIGHT_NONE = "none"
NIGHT_SOUNDS = ((NIGHT_CHIME, "A soft chime"), (NIGHT_NONE, "No sound"))


class Door(models.Model):
    """A door the admin chose to watch."""

    entity_id = models.CharField(max_length=255, unique=True)
    kind = models.CharField(max_length=16, choices=KINDS)
    enabled = models.BooleanField(default=True)
    shown_as = models.CharField(max_length=60)
    ha_name = models.CharField(max_length=120, blank=True, default="")
    room = models.CharField(max_length=80, blank=True, default="")
    first_min = models.PositiveSmallIntegerField(default=DEFAULT_FIRST)
    repeat_min = models.PositiveSmallIntegerField(default=DEFAULT_REPEAT)
    # The opener's own sensors (same HA device), found when the door is chosen.
    obstruction_eid = models.CharField(max_length=255, blank=True, default="")
    refused_eid = models.CharField(max_length=255, blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("shown_as", "entity_id")

    def __str__(self):
        return self.shown_as

    @property
    def is_cover(self):
        return self.kind == COVER


class Opening(models.Model):
    """One time a door was open. The app tracks openings itself: HA resets
    ``last_changed`` on every entity when it restarts, so it can't say which
    opening a door is in."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entity_id = models.CharField(max_length=255, db_index=True)
    opened_at = models.DateTimeField()
    # False when the app first saw the door already open (a first start, a
    # door just chosen or turned on): it has been open since at least then.
    opened_known = models.BooleanField(default=True)
    first_due = models.DateTimeField()
    next_due = models.DateTimeField()
    alerts_sent = models.PositiveIntegerField(default=0)
    first_alert_at = models.DateTimeField(null=True, blank=True)
    last_alert_at = models.DateTimeField(null=True, blank=True)
    last_seen_open = models.DateTimeField()
    phone_state = models.CharField(max_length=16, choices=PHONE_STATES, default=PHONE_NONE)
    clear_sent = models.BooleanField(default=False)
    closed_at = models.DateTimeField(null=True, blank=True)
    # "closed"; "closed_while_away" (HA's history shows a close the app
    # missed and the door is open again: no all-clear); "disabled"; "removed"
    closed_why = models.CharField(max_length=24, blank=True, default="")

    class Meta:
        ordering = ("opened_at",)
        indexes = [models.Index(fields=["entity_id", "closed_at"])]

    def __str__(self):
        return f"{self.entity_id} {self.opened_at:%Y-%m-%d %H:%M}"

    @property
    def alerting(self):
        return self.closed_at is None and self.alerts_sent > 0


class CloseResult(models.Model):
    """A failed Close, kept until the door closes or Close is held again, so
    an app restart doesn't drop its line. A successful one isn't kept here."""

    entity_id = models.CharField(max_length=255, unique=True)
    state = models.CharField(max_length=16)
    started = models.DateTimeField()
    done_at = models.DateTimeField()

    def __str__(self):
        return f"{self.entity_id} {self.state}"


class Prefs(models.Model):
    """App-wide settings (one row)."""

    speakers = models.JSONField(default=list, blank=True)
    volume = models.PositiveSmallIntegerField(default=40)
    night_sound = models.CharField(max_length=8, choices=NIGHT_SOUNDS, default=NIGHT_CHIME)
    phones = models.BooleanField(default=True)
    # The app's pop-up may be showing or queued on a screen: dismiss it when
    # no door is alerting any more, also after a restart. It stays set until
    # the hub accepts the dismissal or the pop-up has expired on its own.
    alert_active = models.BooleanField(default=False)
    alert_pushed_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj
