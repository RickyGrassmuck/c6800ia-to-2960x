/* C6800IA patch: model names like "C6800IA-48FPDR" have fewer '-' parts than
   "WS-C2960X-48FPD-L". Return part [idx] if present, else the first part that
   starts with two digits (e.g. "48FPDR"). Unchanged behaviour for normal names. */
function cdModelSeg(name, idx) {
    var p = String(name).split('-');
    if (p[idx] !== undefined) { return p[idx]; }
    for (var i = 0; i < p.length; i++) { if (/^[0-9]{2}/.test(p[i])) { return p[i]; } }
    return p[p.length - 1];
}
