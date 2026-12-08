"use strict";
// Navigation belongs to the workbench; the embedded document owns its polling.
document.querySelectorAll('header a, header h1, main > nav').forEach(node => node.remove());
document.querySelector('header')?.childNodes.forEach(node => {
  if (node.nodeType === Node.TEXT_NODE) node.remove();
});
