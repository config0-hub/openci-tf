// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
/** Just enough of a document for react-dom to mount, redraw and answer clicks in a test. */
export class TestNode extends EventTarget {
  childNodes: TestNode[] = [];
  parentNode: TestNode | null = null;
  attributes = new Map<string, string>();
  style = { setProperty() {} };
  namespaceURI = "http://www.w3.org/1999/xhtml";
  nodeValue = "";
  constructor(readonly nodeType: number, readonly nodeName: string, readonly ownerDocument: unknown) {
    super();
  }
  get tagName() { return this.nodeName; }
  get firstChild(): TestNode | null { return this.childNodes[0] ?? null; }
  get lastChild(): TestNode | null { return this.childNodes.at(-1) ?? null; }
  get nextSibling(): TestNode | null { return this.parentNode?.childNodes[this.parentNode.childNodes.indexOf(this) + 1] ?? null; }
  get textContent(): string { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(text: string) {
    this.childNodes = [];
    if (text) this.appendChild(Object.assign(new TestNode(3, "#text", this.ownerDocument), { nodeValue: text }));
  }
  setAttribute(name: string, value: unknown) { this.attributes.set(name, String(value)); }
  removeAttribute(name: string) { this.attributes.delete(name); }
  appendChild(child: TestNode) { return this.insertBefore(child, null); }
  insertBefore(child: TestNode, before: TestNode | null) {
    child.parentNode?.removeChild(child);
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
    child.parentNode = this;
    return child;
  }
  removeChild(child: TestNode) {
    this.childNodes.splice(this.childNodes.indexOf(child), 1);
    child.parentNode = null;
    return child;
  }
  all(tag: string): TestNode[] {
    return this.childNodes.flatMap((n) => [...(n.nodeName === tag.toUpperCase() ? [n] : []), ...n.all(tag)]);
  }
}

class TestDocument extends TestNode {
  documentElement = new TestNode(1, "HTML", this);
  body = new TestNode(1, "BODY", this);
  activeElement = this.body;
  defaultView: unknown;
  constructor() { super(9, "#document", null); }
  createElement(tag: string) { return new TestNode(1, tag.toUpperCase(), this); }
  createElementNS(namespaceURI: string, tag: string) { return Object.assign(new TestNode(1, tag, this), { namespaceURI }); }
  createTextNode(text: string) { return Object.assign(new TestNode(3, "#text", this), { nodeValue: text }); }
  getElementById() { return null; }
}

export function testDom() {
  const document = new TestDocument();
  const window = Object.assign(new EventTarget(), {
    document, HTMLIFrameElement: class {}, getSelection: () => null,
    setInterval: (run: () => void, ms: number) => setInterval(run, ms),
    clearInterval: (id: ReturnType<typeof setInterval>) => clearInterval(id),
  });
  document.defaultView = window;
  const root = document.createElement("div");
  // React listens on the root, so a click is delivered there with the button as its target.
  const click = (target: TestNode) => {
    const event = new Event("click");
    Object.defineProperties(event, { target: { value: target }, button: { value: 0 } });
    root.dispatchEvent(event);
  };
  return { document, window, root, click };
}
