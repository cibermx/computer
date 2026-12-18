"""Ventana de chat nativa (AppKit) para conversar con COMPUTER por escrito."""

from __future__ import annotations

import logging
from typing import Callable

import objc
from AppKit import (
    NSBackingStoreBuffered,
    NSBezelBorder,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSMakeRange,
    NSMakeRect,
    NSMakeSize,
    NSObject,
    NSAttributedString,
    NSButton,
    NSScrollView,
    NSTextField,
    NSTextView,
    NSViewHeightSizable,
    NSViewMaxYMargin,
    NSViewMinXMargin,
    NSViewWidthSizable,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
)

logger = logging.getLogger(__name__)


class ChatWindowController(NSObject):
    """Controlador de una ventana sencilla de chat con historial y campo de entrada."""

    def initWithOnSend_onClose_(self, on_send: Callable[[str], None], on_close: Callable[[], None]):
        self = objc.super(ChatWindowController, self).init()
        if self is None:
            return None
        self._on_send = on_send
        self._on_close = on_close
        self._window = None
        self._text_view = None
        self._input = None
        self._build_window()
        return self

    def _build_window(self) -> None:
        width, height = 560, 640
        style = (
            NSWindowStyleMaskTitled
            | NSWindowStyleMaskClosable
            | NSWindowStyleMaskMiniaturizable
            | NSWindowStyleMaskResizable
        )
        window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, width, height),
            style,
            NSBackingStoreBuffered,
            False,
        )
        window.setTitle_("COMPUTER — Chat")
        window.setMinSize_(NSMakeSize(420, 380))
        window.setReleasedWhenClosed_(False)
        window.setDelegate_(self)
        window.center()

        content = window.contentView()

        scroll = NSTextView.scrollableTextView()
        scroll.setFrame_(NSMakeRect(16, 64, width - 32, height - 80))
        scroll.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(NSBezelBorder)
        scroll.setAutohidesScrollers_(True)
        scroll.setDrawsBackground_(False)
        text_view = scroll.documentView()
        text_view.setEditable_(False)
        text_view.setSelectable_(True)
        text_view.setRichText_(True)
        text_view.setDrawsBackground_(False)
        text_view.setTextContainerInset_(NSMakeSize(10.0, 10.0))
        content.addSubview_(scroll)

        input_field = NSTextField.alloc().initWithFrame_(
            NSMakeRect(16, 16, width - 124, 32)
        )
        input_field.setAutoresizingMask_(NSViewWidthSizable | NSViewMaxYMargin)
        input_field.setPlaceholderString_("Escribe una orden o pregunta...")
        input_field.setTarget_(self)
        input_field.setAction_("sendMessage:")
        content.addSubview_(input_field)

        send_button = NSButton.alloc().initWithFrame_(
            NSMakeRect(width - 100, 16, 84, 32)
        )
        send_button.setAutoresizingMask_(NSViewMinXMargin | NSViewMaxYMargin)
        send_button.setTitle_("Enviar")
        send_button.setTarget_(self)
        send_button.setAction_("sendMessage:")
        content.addSubview_(send_button)

        self._window = window
        self._text_view = text_view
        self._input = input_field

    def show(self) -> None:
        try:
            from AppKit import NSApplication

            app = NSApplication.sharedApplication()
            app.activateIgnoringOtherApps_(True)
            self._window.makeKeyAndOrderFront_(None)
            self._window.makeFirstResponder_(self._input)
        except Exception as exc:
            logger.warning("No se pudo mostrar la ventana de chat: %s", exc)

    def sendMessage_(self, _sender) -> None:
        try:
            text = str(self._input.stringValue() or "").strip()
            if not text:
                return
            self._input.setStringValue_("")
            if self._on_send is not None:
                self._on_send(text)
        except Exception as exc:
            logger.debug("Error enviando mensaje de chat: %s", exc)

    def windowWillClose_(self, _notification) -> None:
        try:
            if self._on_close is not None:
                self._on_close()
        except Exception as exc:
            logger.debug("Error cerrando ventana de chat: %s", exc)

    def append_message(self, role: str, text: str) -> None:
        clean = str(text or "").strip()
        if not clean or self._text_view is None:
            return
        role_styles = {
            "user": ("Tú", 0.22, 0.55, 0.98),
            "assistant": ("COMPUTER", 0.30, 0.86, 0.55),
            "tool": ("acción", 0.96, 0.71, 0.25),
            "system": ("sistema", 0.62, 0.68, 0.78),
        }
        label, r, g, b = role_styles.get(role, (role, 0.8, 0.8, 0.8))
        try:
            label_attrs = {
                NSFontAttributeName: NSFont.boldSystemFontOfSize_(12.0),
                NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    r, g, b, 1.0
                ),
            }
            body_attrs = {
                NSFontAttributeName: NSFont.systemFontOfSize_(13.0),
                NSForegroundColorAttributeName: NSColor.labelColor(),
            }
            storage = self._text_view.textStorage()
            storage.beginEditing()
            storage.appendAttributedString_(
                NSAttributedString.alloc().initWithString_attributes_(label + "\n", label_attrs)
            )
            storage.appendAttributedString_(
                NSAttributedString.alloc().initWithString_attributes_(clean + "\n\n", body_attrs)
            )
            storage.endEditing()
            self._text_view.scrollRangeToVisible_(NSMakeRange(storage.length(), 0))
        except Exception as exc:
            logger.debug("No se pudo agregar mensaje al chat: %s", exc)
