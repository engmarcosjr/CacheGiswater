# -*- coding: utf-8 -*-


def classFactory(iface):
    from .plugin import CacheLocalPlugin
    return CacheLocalPlugin(iface)
