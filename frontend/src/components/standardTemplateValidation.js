// Client-side mirror of the server's standard-template rules
// (wa_standard_templates.validate_item; data-model.md §5, FR-015b). The
// server re-validates everything; this only gives the tenant instant
// feedback and keeps Submit off while a selected template is invalid.

export const LIMITS = { header: 60, body: 1024, footer: 60, button: 25 };

// Same shape the server recognises as a variable.
const PLACEHOLDER = /\{([a-z_]+)\}/g;
// Any other single-brace token (`{1}`, `{Customer}`) is almost certainly a
// broken variable, so it's flagged too (the server would send it literally).
const BRACE_TOKEN = /\{([^{}\n]*)\}/g;
const TEMPLATE_NAME = /^[a-z0-9_]{1,512}$/;

export const placeholder = (key) => `{${key}}`;

export function placeholdersIn(text) {
    return Array.from(String(text || '').matchAll(PLACEHOLDER), m => m[1]);
}

function oddTokens(text) {
    const s = String(text || '');
    const out = [];
    if (/\{\{|\}\}/.test(s)) out.push('{{n}}');
    const scrubbed = s.replace(/\{\{[^{}]*\}\}/g, '');
    for (const m of scrubbed.matchAll(BRACE_TOKEN)) {
        if (!/^[a-z_]+$/.test(m[1])) out.push(m[0]);
    }
    return out;
}

// Business details the owner hasn't filled in: there would be nothing to send.
const emptyDetails = (counts, variables) => variables.filter(v => v.available === false && counts[v.key])
    .map(v => `${placeholder(v.key)} is empty in your Business Details. Fill it in there first`);

export function countPlaceholders(text) {
    const counts = {};
    placeholdersIn(text).forEach(k => { counts[k] = (counts[k] || 0) + 1; });
    return counts;
}

/**
 * Validate one dialog item.
 * @param item { name, header, body, footer, buttons, use_existing, existing,
 *               existingName, variables:[{key,label}], fixed_order }
 * @returns { errors: string[], counts: {key:n} }
 */
export function validateItem(item) {
    const errors = [];
    if (item.use_existing && item.existing) {
        // Nothing goes to Meta; the existing template is linked as-is.
        return { errors, counts: {} };
    }
    const variables = item.variables || [];
    const required = variables.map(v => v.key);
    // The tenant's own template may already leave some variables out.
    const optional = (item.variables || []).filter(v => v.required === false).map(v => v.key);
    const body = item.body || '';
    const found = placeholdersIn(body);
    const counts = countPlaceholders(body);

    const name = (item.name || '').trim();
    if (!name) errors.push('Template name is required');
    else if (!TEMPLATE_NAME.test(name)) errors.push('Template name may only use lowercase letters, numbers and _');
    else if (item.existing && item.existingName && name === item.existingName) {
        errors.push(`A template named "${name}" already exists. Choose "Use existing" or give it a new name`);
    }

    if (!body.trim()) errors.push('Body text is required');
    required.forEach(k => {
        if (!counts[k] && !optional.includes(k)) errors.push(`Missing variable ${placeholder(k)}`);
    });
    Object.keys(counts).forEach(k => {
        if (!required.includes(k)) {
            // The Message Templates editor lists many variables; naming them all wouldn't help.
            if (variables.some(v => v.group)) errors.push(`Unknown variable ${placeholder(k)}: pick one with "Add variable"`);
            else errors.push(required.length
                ? `Unknown variable ${placeholder(k)}: this template can only use ${required.map(placeholder).join(', ')}`
                : `Unknown variable ${placeholder(k)}: this template has no variables`);
        } else if (counts[k] > 1) {
            errors.push(`Variable ${placeholder(k)} must appear exactly once (found ${counts[k]})`);
        }
    });
    const odd = oddTokens(body);
    if (odd.includes('{{n}}')) errors.push('Use "Insert variable" instead of {{1}}-style numbers');
    odd.filter(t => t !== '{{n}}').forEach(t => errors.push(`Unknown variable ${t}`));

    errors.push(...emptyDetails(counts, variables));
    for (const m of body.matchAll(/(\{[a-z_]+\})\s*(\{[a-z_]+\})/g)) errors.push(`Put some words between ${m[1]} and ${m[2]}`);

    const trimmed = body.trim();
    if (/^\{[a-z_]+\}/.test(trimmed)) errors.push('Body must not start with a variable. Add some words before it');
    if (/\{[a-z_]+\}$/.test(trimmed)) errors.push('Body must not end with a variable. Add some words or punctuation after it');
    if (item.fixed_order && required.length && found.length === required.length
        && required.every(k => counts[k] === 1) && found.some((k, i) => k !== required[i])) {
        errors.push(`The variables of this template must stay in this order: ${required.map(placeholder).join(', ')}`);
    }

    if (body.length > LIMITS.body) errors.push(`Body is longer than ${LIMITS.body} characters`);
    [['Header', item.header, LIMITS.header], ['Footer', item.footer, LIMITS.footer]].forEach(([label, text, max]) => {
        if (!text) return;
        if (text.length > max) errors.push(`${label} is longer than ${max} characters`);
        if (placeholdersIn(text).length || oddTokens(text).length) errors.push(`${label} cannot contain a variable`);
    });
    (item.buttons || []).forEach((b, i) => {
        const t = b?.text || '';
        if (!t.trim()) errors.push(`Button ${i + 1} text is required`);
        else if (t.length > LIMITS.button) errors.push(`Button ${i + 1} text is longer than ${LIMITS.button} characters`);
        if (placeholdersIn(t).length) errors.push(`Button ${i + 1} text cannot contain a variable`);
    });

    return { errors, counts };
}

// "Send by hand" texts (wa_standard_templates.validate_manual).
export function validateManualText(text, variables) {
    const errors = [];
    const counts = countPlaceholders(text);
    const allowed = variables.map(v => v.key);
    if (!String(text || '').trim()) errors.push('The message cannot be empty');
    variables.filter(v => v.required && !counts[v.key]).forEach(v => errors.push(`Missing variable ${placeholder(v.key)}`));
    Object.keys(counts).forEach(k => {
        if (!allowed.includes(k)) errors.push(`Unknown variable ${placeholder(k)}: pick one with "Add variable"`);
        else if (counts[k] > 1) errors.push(`Variable ${placeholder(k)} can appear only once`);
    });
    oddTokens(text).forEach(t => errors.push(`Unknown variable ${t}`));
    errors.push(...emptyDetails(counts, variables));
    if (String(text || '').length > LIMITS.body) errors.push(`The message is longer than ${LIMITS.body} characters`);
    return { errors, counts };
}

// Text split into plain parts and variables, for showing variables by name.
export function splitVariables(text) {
    const out = [];
    let last = 0;
    for (const m of String(text || '').matchAll(PLACEHOLDER)) {
        if (m.index > last) out.push({ text: text.slice(last, m.index) });
        out.push({ variable: m[1] });
        last = m.index + m[0].length;
    }
    if (last < String(text || '').length) out.push({ text: text.slice(last) });
    return out;
}

// True when the words (variables aside) are mostly Arabic script.
export function looksArabic(text) {
    const words = String(text || '').replace(PLACEHOLDER, ' ');
    const arabic = (words.match(/[\u0600-\u06ff\u0750-\u077f]/g) || []).length;
    const latin = (words.match(/[a-z]/gi) || []).length;
    return arabic > latin;
}

// Insert `{key}` into `text` at [start, end), returning the new text and the
// caret position right after the inserted placeholder.
export function insertAt(text, start, end, key) {
    const src = String(text || '');
    const s = Math.max(0, Math.min(start ?? src.length, src.length));
    const e = Math.max(s, Math.min(end ?? s, src.length));
    const token = placeholder(key);
    return { text: src.slice(0, s) + token + src.slice(e), caret: s + token.length };
}

// `{customer_name}` <-> `{Customer name}`: owners read and edit variables by
// name, the server stores keys. Anything else in braces passes through.
export function toLabels(text, variables) {
    return String(text || '').replace(PLACEHOLDER, (whole, key) => {
        const v = variables.find(x => x.key === key);
        return v ? `{${v.label}}` : whole;
    });
}
export function toKeys(text, variables) {
    return String(text || '').replace(BRACE_TOKEN, (whole, name) => {
        const v = variables.find(x => x.label.toLowerCase() === name.trim().toLowerCase());
        return v ? placeholder(v.key) : whole;
    });
}

// What is left of a variable after one of its braces was deleted.
export const hasBrokenVariable = (text) => /[{}]/.test(String(text || '').replace(/\{[^{}\n]*\}/g, ''));

// Put a variable (by name) at the caret, with a space where it would touch a word.
export function insertVariable(shown, start, end, label) {
    const src = String(shown || '');
    const s = Math.max(0, Math.min(start ?? src.length, src.length));
    const e = Math.max(s, Math.min(end ?? s, src.length));
    const before = /[\p{L}\p{N}.,!?:;،؛؟}]$/u.test(src.slice(0, s)) ? ' ' : '';
    const after = /^[\p{L}\p{N}{]/u.test(src.slice(e)) ? ' ' : '';
    const token = `${before}{${label}}`;
    return { text: src.slice(0, s) + token + after + src.slice(e), caret: s + token.length };
}

// Backspace right after a variable removes all of it, not just the brace.
export function removeVariableBefore(shown, caret) {
    const token = /\{[^{}\n]*\}$/.exec(String(shown || '').slice(0, caret));
    return token ? { text: shown.slice(0, token.index) + shown.slice(caret), caret: token.index } : null;
}
