"""``{% load dw_navpath %}{% dw_settings "Display" %}``: Settings paths built like the hub's.

Named apart from the hub's own ``navpath`` library, which is also loaded when this app runs
inside the hub.
"""
from django import template

from .. import navpath

register = template.Library()


@register.simple_tag
def dw_path(*parts):
    return navpath.path(*parts)


@register.simple_tag
def dw_settings(*parts):
    return navpath.settings(*parts)


@register.simple_tag
def dw_after(words):
    return navpath.after(words)


@register.simple_tag
def dw_whole(words):
    return navpath.whole(words)
