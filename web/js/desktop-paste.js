// The user's clipboard onto a program's desktop (SPEC §5 "Desktop"): what a clipboard holds, which
// keys mean paste, the request. No DOM in here, so the rules can be tested on their own.

import { request } from './api.js';
import { attachmentProblem, pastedImages, sniffImage } from './attachments.js';

export const MAX_PASTE_TEXT_BYTES = 400000; // as UTF-8; the server has the same limit

// X keysyms
const CONTROL_L = 0xffe3;
const ALT_L = 0xffe9;
const SUPER_L = 0xffeb;
const LETTER_V = 0x76;

export function isMac(nav = navigator) {
  return /mac|iphone|ipad/i.test(nav.userAgentData?.platform || nav.platform || '');
}

/** Is this key event the letter, also on a layout whose own letters are not Latin? */
function isLetter(e, letter) {
  const key = String(e.key || '').toLowerCase();
  return key === letter || (/^[^\x00-\x7f]$/.test(key) && e.code === `Key${letter.toUpperCase()}`);
}

/**
 * The browser's own paste shortcut: Cmd+V on a Mac, Ctrl+V elsewhere. On a Mac Ctrl+V fires no
 * paste event; it goes to the desktop like any other key and pastes what the desktop has.
 */
export function isPasteShortcut(e, mac) {
  if (e.shiftKey || e.altKey || !isLetter(e, 'v')) return false;
  return mac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
}

/** Ctrl+C / Ctrl+X (also Ctrl+Shift+C, a terminal's copy): the desktop is about to copy something itself. */
export function isDesktopCopy(e) {
  return e.ctrlKey && !e.altKey && !e.metaKey && (isLetter(e, 'c') || isLetter(e, 'x'));
}

const textContent = (text) => (text ? { text: text.replace(/\r\n?/g, '\n') } : null);

/** What a paste event or a drop carries: {image: File}, {text}, or null for nothing usable. */
export function contentOf(transfer) {
  if (!transfer) return null;
  const images = pastedImages(transfer);
  if (images.length) return { image: images[0] };
  return textContent(String(transfer.getData('text/plain') || ''));
}

/** The same for navigator.clipboard.read(). Text beside a picture of it is what the user copied. */
export async function contentOfItems(items) {
  let image = null;
  for (const item of items) {
    if (item.types.includes('text/plain')) {
      const text = await (await item.getType('text/plain')).text();
      if (text.trim()) return textContent(text);
    }
    const type = item.types.find((t) => t.startsWith('image/'));
    if (type && !image) image = await item.getType(type);
  }
  return image ? { image } : null;
}

/** Send {text} or {image} to the desktop's clipboard. Rejects with an Error that can be shown. */
export async function sendToClipboard(programId, content) {
  const path = `/api/programs/${programId}/clipboard`;
  if (!content.image) {
    if (!content.text) throw new Error('There is no text to send.');
    if (new TextEncoder().encode(content.text).length > MAX_PASTE_TEXT_BYTES) {
      throw new Error('The text is too large: at most 400,000 bytes can be pasted.');
    }
    return request('POST', path, { json: { text: content.text } });
  }
  const head = new Uint8Array(await content.image.slice(0, 16).arrayBuffer());
  const problem = attachmentProblem(content.image, head);
  if (problem) throw new Error(problem);
  return request('POST', path, { body: content.image, contentType: sniffImage(head) });
}

/**
 * Press Ctrl+V on the desktop. The user's own modifier went to the desktop before the V was held
 * back and may still be down there: noVNC turns a Mac's Cmd into Alt (left) or Super (right), and
 * Ctrl+Alt+V is no paste, so those are released first. `ctrlHeld`: the user still holds the left
 * Ctrl, so it is pressed again afterwards and a following shortcut keeps its Ctrl.
 */
export function pressPaste(rfb, { mac = false, ctrlHeld = false } = {}) {
  if (mac) {
    rfb.sendKey(ALT_L, 'MetaLeft', false);
    rfb.sendKey(SUPER_L, 'MetaRight', false);
  }
  rfb.sendKey(CONTROL_L, 'ControlLeft', true);
  rfb.sendKey(LETTER_V, 'KeyV', true);
  rfb.sendKey(LETTER_V, 'KeyV', false);
  rfb.sendKey(CONTROL_L, 'ControlLeft', false);
  if (ctrlHeld) rfb.sendKey(CONTROL_L, 'ControlLeft', true);
}

/** The confirmation. `pressed`: Ctrl+V was already sent to the desktop. */
export function pasteMessage(name, content, reply, pressed) {
  const what = content.image ? 'Image' : 'Text';
  const next = pressed ? 'and pasted' : '- press Ctrl+V in the desktop';
  let text = `${what} copied to ${name}'s clipboard ${next}.`;
  if (content.image) {
    text += reply && reply.saved_path
      ? ` Also saved to its inbox (${reply.saved_path}); pasted images stay there until deleted.`
      : ' It could not be saved to the inbox.';
  }
  return text;
}
