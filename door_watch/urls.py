from django.urls import path

from . import views

urlpatterns = [
    # Everyone the app is shared with (guests included).
    path("", views.index, name="door_watch_index"),
    path("state.json", views.state, name="door_watch_state"),
    path("popup/", views.popup, name="door_watch_popup"),
    path("popup/state.json", views.popup_state, name="door_watch_popup_state"),
    path("close/", views.close, name="door_watch_close"),
    # Admins only (each view checks the signed identity).
    path("settings/", views.settings_page, name="door_watch_settings"),
    path("settings/doors/", views.choose, name="door_watch_choose"),
    path("settings/doors/candidates.json", views.candidates, name="door_watch_candidates"),
    path("settings/test-sound/", views.test_sound, name="door_watch_test_sound"),
]
