import React, { useState, useEffect, useMemo, useRef, useCallback } from 'react';
import {
    Alert, Box, Button, Chip, CircularProgress, Collapse, Dialog, DialogActions, DialogContent, DialogTitle,
    ListItemText, ListSubheader, Menu, MenuItem, Paper, Stack, TextField, ToggleButton, ToggleButtonGroup, Typography, alpha, useMediaQuery, useTheme,
} from '@mui/material';
import {
    Edit as EditIcon, Refresh as RefreshIcon, ExpandMore as ExpandMoreIcon, ExpandLess as ExpandLessIcon,
    OpenInNew as OpenInNewIcon, Add as AddIcon, Check as CheckIcon,
} from '@mui/icons-material';
import { useAppContext } from '../context/AppContext.js';
import { shownValue } from '../utils/fillMessage';
import WhatsAppTemplatesManager from './WhatsAppTemplatesManager.js';
import {
    validateItem, validateManualText, insertVariable, removeVariableBefore, hasBrokenVariable, toLabels, toKeys,
    placeholder, splitVariables, looksArabic, LIMITS,
} from './standardTemplateValidation';

// Settings → Message Templates: every WhatsApp message the app sends, in
// words, with one editor for all of them (backend: wa_messages.py).

const GROUPS = [
    { title: 'Payments and subscriptions', has: (k) => !/^(bulk|reseller|forward)_/.test(k) },
    { title: 'Announcements to many customers', has: (k) => k.startsWith('bulk_') },
    { title: 'Resellers', has: (k) => k.startsWith('reseller_') },
    { title: 'Your own team', has: (k) => k.startsWith('forward_') },
];

const STATUS = {
    APPROVED: { label: 'In use', color: 'success' },
    PENDING: { label: 'Waiting for Meta', color: 'info' },
    REJECTED: { label: 'Rejected by Meta', color: 'error' },
    PAUSED: { label: 'Paused by Meta', color: 'warning' },
    DISABLED: { label: 'Turned off by Meta', color: 'error' },
};
const LANGUAGES = [['en', 'English'], ['ar', 'Arabic'], ['fr', 'French']];
// While a wording is in review, ask Meta again this often (and at most this many times).
const RECHECK_MS = 30000;
const RECHECK_MAX = 20;

const errText = (err, fallback) => err?.response?.data?.error || err?.response?.data?.msg || err?.message || fallback;
const languageName = (code) => (LANGUAGES.find(([c]) => c === code) || [code, code])[1];
const cardSx = { p: { xs: 1.75, sm: 2.25 }, borderRadius: '16px' };
const fieldSx = { '& .MuiOutlinedInput-root': { borderRadius: '12px' } };
const buttonSx = { textTransform: 'none', fontWeight: 600, borderRadius: '10px' };

// A message as it looks in WhatsApp. `values` fills the variables in;
// without it they show by name.
const Bubble = ({ wording, variables = [], values, muted }) => {
    const theme = useTheme();
    const label = (key) => variables.find(v => v.key === key)?.label || key;
    const parts = (text) => splitVariables(text).map((p, i) => {
        if (!p.variable) return <React.Fragment key={i}>{p.text}</React.Fragment>;
        // Plain text, as WhatsApp shows it, so "$25.00" reads the same in Arabic.
        if (values) return <React.Fragment key={i}>{values[p.variable] ?? placeholder(p.variable)}</React.Fragment>;
        return (
            <Box component="bdi" key={i} sx={{
                px: 0.75, py: 0.125, mx: 0.125, borderRadius: '6px', fontSize: '0.85em', fontWeight: 600,
                bgcolor: alpha(theme.palette.primary.main, 0.12), color: theme.palette.primary.dark,
                boxDecorationBreak: 'clone', WebkitBoxDecorationBreak: 'clone',
            }}>{label(p.variable)}</Box>
        );
    });
    return (
        <Box sx={{ maxWidth: 480, borderRadius: '4px 14px 14px 14px', overflow: 'hidden', opacity: muted ? 0.75 : 1,
            bgcolor: alpha('#25D366', 0.1), border: `1px solid ${alpha('#128C7E', 0.18)}` }}>
            <Box sx={{ px: 1.75, py: 1.25 }}>
                {wording.header && <Typography dir="auto" variant="body2" sx={{ fontWeight: 700, mb: 0.5 }}>{wording.header}</Typography>}
                <Typography dir="auto" variant="body2" component="div" sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', lineHeight: 1.7 }}>
                    {parts(wording.body)}
                </Typography>
                {wording.footer && <Typography dir="auto" variant="caption" color="text.secondary" component="div" sx={{ mt: 0.5 }}>{wording.footer}</Typography>}
            </Box>
            {(wording.buttons || []).map((b, i) => (
                <Box key={i} dir="auto" sx={{ borderTop: `1px solid ${alpha('#128C7E', 0.18)}`, py: 0.9, textAlign: 'center', color: '#0b7a6c', fontWeight: 600, fontSize: 14 }}>
                    <OpenInNewIcon sx={{ fontSize: 14, mr: 0.5, verticalAlign: '-2px' }} />{b.text}
                </Box>
            ))}
        </Box>
    );
};

const VARIABLE_GROUPS = [
    ['message', 'This message'], ['customer', 'About the customer'], ['reseller', 'About the reseller'],
    ['business', 'Your business'],
];

// The "Add variable" button and its list: every detail the app can fill in for
// this message, by name, with an example of what will be sent.
const AddVariable = ({ variables, counts, onPick }) => {
    const [anchor, setAnchor] = useState(null);
    const items = VARIABLE_GROUPS.flatMap(([group, title]) => {
        // Those still free to pick come first.
        const inGroup = variables.filter(v => (v.group || 'message') === group)
            .sort((a, b) => Boolean(counts[a.key]) - Boolean(counts[b.key]));
        if (!inGroup.length) return [];
        return [
            <ListSubheader key={group} sx={{ lineHeight: '32px', fontWeight: 700, bgcolor: 'background.paper' }}>{title}</ListSubheader>,
            ...inGroup.map(v => {
                const used = Boolean(counts[v.key]);
                const empty = v.available === false;
                return (
                    <MenuItem key={v.key} disabled={used || empty} onClick={() => { setAnchor(null); onPick(v); }} sx={{ gap: 2 }}>
                        <ListItemText primary={v.label} secondary={empty ? 'Fill it in under Business Details first'
                            : <>For example: <bdi>{v.example}</bdi></>}
                            primaryTypographyProps={{ fontWeight: 600 }} secondaryTypographyProps={{ noWrap: true }} />
                        {used && <Typography variant="caption" sx={{ display: 'flex', alignItems: 'center', gap: 0.5 }}>
                            <CheckIcon sx={{ fontSize: 16 }} />In the text</Typography>}
                    </MenuItem>
                );
            }),
        ];
    });
    return (
        <>
            <Button variant="contained" disableElevation startIcon={<AddIcon />} onClick={(e) => setAnchor(e.currentTarget)}
                aria-haspopup="menu" aria-expanded={Boolean(anchor)} sx={buttonSx}>Add variable</Button>
            <Menu anchorEl={anchor} open={Boolean(anchor)} onClose={() => setAnchor(null)} disableRestoreFocus
                MenuListProps={{ dense: true, 'aria-label': 'Variables' }}
                PaperProps={{ sx: { width: 340, maxWidth: 'calc(100vw - 32px)', maxHeight: '60vh', borderRadius: '12px' } }}>
                {items}
            </Menu>
        </>
    );
};

// One dialog for both kinds: `message` (goes to Meta) or `manual` (saved at once).
const EditDialog = ({ message, manual, defaultLanguage, onClose, onSave }) => {
    const theme = useTheme();
    const fullScreen = useMediaQuery(theme.breakpoints.down('sm'));
    const source = manual ? { body: manual.text } : (message.pending || message.current || message.default);
    const start = useMemo(() => ({
        header: source.header || '', body: source.body || '', footer: source.footer || '',
        buttons: (source.buttons || []).map(b => ({ ...b })), language: source.language || defaultLanguage,
    }), []); // eslint-disable-line react-hooks/exhaustive-deps
    const { label, when, variables } = manual || message;
    const [form, setForm] = useState(start);
    // The text as typed, with variables by name; form.body holds it by key.
    const [shown, setShown] = useState(() => toLabels(start.body, variables));
    const [languagePicked, setLanguagePicked] = useState(false);
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState('');
    const bodyRef = useRef(null);
    const caret = useRef({});

    const { errors: found, counts } = manual
        ? validateManualText(form.body, variables)
        : validateItem({ ...form, name: 'x', variables, fixed_order: message.fixed_order });
    const named = (text) => toLabels(text, variables);
    const errors = found.map(named);
    if (hasBrokenVariable(shown)) errors.push('Part of a variable was deleted. Remove what is left of it and add it again');
    const missing = variables.filter(v => v.required && !counts[v.key]);
    const dirty = JSON.stringify(form) !== JSON.stringify(start);
    const arabic = manual ? looksArabic(form.body) : form.language === 'ar';
    const examples = Object.fromEntries(variables.filter(v => v.example).map(v => [v.key, shownValue(v.key, v.example, arabic)]));
    const lost = !manual && !message.pending ? (message.current?.unsupported || []) : [];

    const setText = (text) => {
        setShown(text);
        const body = toKeys(text, variables);
        setForm(f => {
            // Follow the script being typed until the owner picks a language.
            const language = languagePicked || !body.trim() ? f.language
                : looksArabic(body) ? 'ar' : (f.language === 'ar' ? (defaultLanguage === 'ar' ? 'en' : defaultLanguage) : f.language);
            return { ...f, body, language };
        });
    };
    const rememberCaret = (e) => { caret.current = { start: e.target.selectionStart, end: e.target.selectionEnd }; };
    const change = ({ text, caret: at }) => {
        setText(text);
        caret.current = { start: at, end: at };
        window.requestAnimationFrame(() => {
            bodyRef.current?.focus();
            bodyRef.current?.setSelectionRange?.(at, at);
        });
    };
    const insert = (v) => change(insertVariable(shown, caret.current.start, caret.current.end, v.label));
    const onBodyKey = (e) => {
        const { selectionStart: from, selectionEnd: to } = e.target;
        const next = e.key === 'Backspace' && from === to && removeVariableBefore(shown, from);
        if (next) {
            e.preventDefault();
            change(next);
        }
    };
    const useDefault = () => {
        if (manual) setText(named(manual.default));
        else {
            setShown(named(message.default.body));
            setLanguagePicked(false);
            setForm({ ...message.default, header: message.default.header || '', footer: message.default.footer || '', language: 'en' });
        }
    };
    const save = async () => {
        setSaving(true);
        setError('');
        try {
            await onSave(form);
        } catch (err) {
            setError(named(errText(err, 'The message could not be saved.')));
            setSaving(false);
        }
    };

    const languages = LANGUAGES.some(([c]) => c === form.language) ? LANGUAGES : [...LANGUAGES, [form.language, form.language]];
    const text = (field, fieldLabel, max) => (
        <TextField fullWidth size="small" label={fieldLabel} value={form[field]} inputProps={{ dir: 'auto' }}
            onChange={(e) => setForm(f => ({ ...f, [field]: e.target.value }))}
            helperText={`${form[field].length}/${max}`} FormHelperTextProps={{ sx: { textAlign: 'right', mr: 0 } }} sx={fieldSx} />
    );

    return (
        <Dialog open fullWidth maxWidth="md" fullScreen={fullScreen}
            onClose={(_, reason) => { if (!saving && !(dirty && reason === 'backdropClick')) onClose(); }}>
            <DialogTitle sx={{ fontWeight: 700, pb: 0.5 }}>
                {label}
                <Typography variant="body2" color="text.secondary">{when}</Typography>
            </DialogTitle>
            <DialogContent sx={{ px: { xs: 2, sm: 3 } }}>
                <Box sx={{ display: 'grid', gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'minmax(0, 1.25fr) minmax(0, 1fr)' }, gap: 3, pt: 1.5 }}>
                    <Stack spacing={2}>
                        {lost.length > 0 && (
                            <Alert severity="warning" sx={{ borderRadius: '12px' }}>
                                Your current template also has {lost.join(' and ')}. This editor can't keep that, so the new
                                version will go out without it.
                            </Alert>
                        )}
                        <Box>
                            <TextField fullWidth multiline minRows={5} label="Message" value={shown}
                                inputRef={bodyRef} inputProps={{ dir: 'auto' }}
                                onChange={(e) => { setText(e.target.value); rememberCaret(e); }}
                                onSelect={rememberCaret} onFocus={rememberCaret} onKeyDown={onBodyKey}
                                helperText={`${form.body.length}/${LIMITS.body}`}
                                FormHelperTextProps={{ sx: { textAlign: 'right', mr: 0 } }} sx={fieldSx} />
                            {variables.length > 0 ? (
                                <Box sx={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', columnGap: 1.5, rowGap: 1 }}>
                                    <AddVariable variables={variables} counts={counts} onPick={insert} />
                                    <Typography variant="caption" color="text.secondary" sx={{ flex: '1 1 200px' }}>
                                        Variables are the parts in {'{ }'}. The app fills them in for each person.
                                    </Typography>
                                    {missing.length > 0 && (
                                        <Box sx={{ flexBasis: '100%', display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 0.75 }}>
                                            <Typography variant="caption" color="error">Still needed:</Typography>
                                            {missing.map(v => (
                                                <Chip key={v.key} size="small" color="error" variant="outlined" icon={<AddIcon />} label={v.label}
                                                    onClick={() => insert(v)} aria-label={`Add ${v.label}`} />
                                            ))}
                                        </Box>
                                    )}
                                </Box>
                            ) : (
                                <Typography variant="caption" color="text.secondary">This message is the same for everyone.</Typography>
                            )}
                        </Box>
                        {!manual && form.buttons.map((b, i) => (
                            <TextField key={i} fullWidth size="small" label="Button text" value={b.text} inputProps={{ dir: 'auto' }}
                                onChange={(e) => setForm(f => ({ ...f, buttons: f.buttons.map((x, j) => (j === i ? { ...x, text: e.target.value } : x)) }))}
                                helperText="The button opens the customer's own payment page." sx={fieldSx} />
                        ))}
                        {!manual && (
                            <Box sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr', sm: '1fr 1fr' }, gap: 2 }}>
                                {text('header', 'Title (optional)', LIMITS.header)}
                                {text('footer', 'Small print (optional)', LIMITS.footer)}
                                <TextField select fullWidth size="small" label="Language" value={form.language} sx={fieldSx}
                                    onChange={(e) => { setLanguagePicked(true); setForm(f => ({ ...f, language: e.target.value })); }}
                                    helperText="Meta reviews the text in this language">
                                    {languages.map(([code, name]) => <MenuItem key={code} value={code}>{name}</MenuItem>)}
                                </TextField>
                            </Box>
                        )}
                    </Stack>
                    <Box>
                        <Typography variant="subtitle2" sx={{ mb: 1 }}>Example</Typography>
                        <Bubble wording={form} values={examples} />
                        <Button size="small" onClick={useDefault} sx={{ ...buttonSx, mt: 1.5 }}>Start from the app's wording</Button>
                        {dirty && errors.length > 0 && (
                            <Alert severity="error" sx={{ mt: 1.5, borderRadius: '12px' }}>
                                {errors.map(e => <div key={e}>{e}</div>)}
                            </Alert>
                        )}
                        {error && <Alert severity="error" sx={{ mt: 1.5, borderRadius: '12px' }}>{error}</Alert>}
                    </Box>
                </Box>
            </DialogContent>
            <DialogActions sx={{ px: { xs: 2, sm: 3 }, py: 2, flexWrap: 'wrap', gap: 1, justifyContent: 'space-between' }}>
                <Typography variant="caption" color="text.secondary" sx={{ flex: '1 1 240px' }}>
                    {manual ? 'Used from the next message you send.'
                        : 'Meta checks the new text first. Customers keep getting the current one until Meta approves it.'}
                </Typography>
                <Box sx={{ display: 'flex', gap: 1, ml: 'auto' }}>
                    <Button onClick={onClose} disabled={saving} sx={buttonSx}>Cancel</Button>
                    <Button variant="contained" onClick={save} disabled={saving || !dirty || errors.length > 0} sx={buttonSx}
                        startIcon={saving ? <CircularProgress size={16} color="inherit" /> : null}>
                        {manual ? 'Save' : 'Send to Meta'}
                    </Button>
                </Box>
            </DialogActions>
        </Dialog>
    );
};

const MessageCard = ({ message, canEdit, busy, onEdit, onDiscard }) => {
    const { current, pending, variables } = message;
    const status = current ? (STATUS[current.status] || { label: current.status, color: 'default' })
        : { label: 'Not set up yet', color: 'default' };
    const working = current?.status === 'APPROVED';
    const rejected = pending && pending.status !== 'PENDING';
    return (
        <Paper variant="outlined" sx={cardSx} data-testid={`message-${message.key}`}>
            <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5, mb: 1.5 }}>
                <Box sx={{ flex: 1, minWidth: 0 }}>
                    <Typography variant="subtitle1" component="h3" sx={{ fontWeight: 700, lineHeight: 1.3 }}>{message.label}</Typography>
                    <Typography variant="body2" color="text.secondary">{message.when}</Typography>
                </Box>
                <Button size="small" variant="outlined" startIcon={<EditIcon />} disabled={!canEdit || busy} onClick={onEdit}
                    aria-label={`Edit ${message.label}`} sx={{ ...buttonSx, flexShrink: 0 }}>Edit</Button>
            </Box>
            <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75, mb: 1 }}>
                <Chip size="small" label={status.label} color={status.color} />
                {current && <Chip size="small" variant="outlined" label={languageName(current.language)} />}
                {current?.category === 'MARKETING' && message.category !== 'MARKETING' && (
                    <Chip size="small" variant="outlined" color="warning" label="Meta counts it as marketing" />
                )}
            </Box>
            {!working && current?.rejected_reason && (
                <Typography variant="body2" color="error" sx={{ mb: 1 }}>{current.rejected_reason}</Typography>
            )}
            <Bubble wording={current || message.default} variables={variables} muted={!current} />
            {!current && (
                <Typography variant="caption" color="text.secondary" component="div" sx={{ mt: 0.75 }}>
                    This is the app's suggested wording. Nothing is sent until you send a wording to Meta and it's approved.
                </Typography>
            )}
            {pending && (
                <Box sx={{ mt: 2, pt: 2, borderTop: 1, borderColor: 'divider' }}>
                    <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.75, alignItems: 'center', mb: 1 }}>
                        <Typography variant="subtitle2">Your new wording</Typography>
                        <Chip size="small" color={rejected ? 'error' : 'info'}
                            label={(STATUS[pending.status] || { label: pending.status }).label} />
                        <Chip size="small" variant="outlined" label={languageName(pending.language)} />
                    </Box>
                    {rejected && (
                        <Alert severity="error" sx={{ mb: 1, borderRadius: '12px' }}>
                            {pending.rejected_reason || 'Meta gave no reason.'}
                        </Alert>
                    )}
                    <Bubble wording={pending} variables={variables} />
                    <Box sx={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 1, mt: 1 }}>
                        <Typography variant="caption" color="text.secondary" sx={{ flex: '1 1 220px' }}>
                            {!working ? (rejected ? 'Edit it and send it again.' : 'It goes into use as soon as Meta approves it.')
                                : rejected ? 'Customers still get the current text above. Edit this one to try again.'
                                    : 'Customers get the current text above until Meta approves this one. It then switches by itself.'}
                        </Typography>
                        <Button size="small" color="inherit" disabled={busy} onClick={onDiscard} sx={buttonSx}>
                            {working ? 'Keep the current text' : 'Remove'}
                        </Button>
                    </Box>
                </Box>
            )}
        </Paper>
    );
};

const MessageTemplates = ({ onChanged }) => {
    const { apiService, setSnackbar } = useAppContext();
    const [data, setData] = useState(null);
    const [loadError, setLoadError] = useState('');
    const [kind, setKind] = useState(null); // 'auto' | 'manual'; null = follow the sending mode
    const [editing, setEditing] = useState(null); // { message } | { manual }
    const [busyKey, setBusyKey] = useState('');
    const [syncing, setSyncing] = useState(false);
    const [advanced, setAdvanced] = useState(false);
    const alive = useRef(true);
    const rechecks = useRef(0);
    const onChangedRef = useRef(onChanged);
    onChangedRef.current = onChanged;

    useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

    const load = useCallback(async () => {
        const res = await apiService.fetchWaMessages();
        if (alive.current) setData(res.data);
        return res.data;
    }, [apiService]);

    const refresh = useCallback(async ({ quiet = false } = {}) => {
        if (!quiet) setSyncing(true);
        try {
            await apiService.syncWhatsAppTemplates();
            await load();
            if (onChangedRef.current) onChangedRef.current();
        } catch (err) {
            if (!quiet && alive.current) setSnackbar({ open: true, message: errText(err, 'Could not read the templates from Meta.'), severity: 'error' });
        } finally {
            if (!quiet && alive.current) setSyncing(false);
        }
    }, [apiService, load, setSnackbar]);

    const start = useCallback(async () => {
        setLoadError('');
        try {
            const first = await load();
            // Something may have been approved, or made in Meta, since the last visit.
            if (first.can_edit && first.messages.some(m => !m.current || m.pending?.status === 'PENDING')) await refresh({ quiet: true });
        } catch (err) {
            if (alive.current) setLoadError(errText(err, 'Could not load the messages.'));
        }
    }, [load, refresh]);
    useEffect(() => { start(); }, [start]);

    const waiting = Boolean(data?.can_edit && data.messages.some(m => (m.pending || m.current)?.status === 'PENDING'));
    useEffect(() => {
        if (!waiting) return undefined;
        const timer = setInterval(() => {
            if (document.hidden || rechecks.current >= RECHECK_MAX) return;
            rechecks.current += 1;
            refresh({ quiet: true });
        }, RECHECK_MS);
        return () => clearInterval(timer);
    }, [waiting, refresh]);

    const replaceMessage = (m) => {
        setData(d => ({ ...d, messages: d.messages.map(x => (x.key === m.key ? m : x)) }));
        if (onChangedRef.current) onChangedRef.current();
    };
    const saveMessage = async (form) => {
        const { key } = editing.message;
        const res = await apiService.submitWaMessage(key, {
            language: form.language, header: form.header.trim() || null, body: form.body.trim(),
            footer: form.footer.trim() || null, buttons: form.buttons,
        });
        rechecks.current = 0;
        replaceMessage(res.data.message);
        setEditing(null);
        setSnackbar({ open: true, severity: 'success', message: res.data.message.pending
            ? 'Sent to Meta. It goes into use once Meta approves it.' : 'Approved by Meta and now in use.' });
    };
    const saveManual = async (form) => {
        const res = await apiService.saveWaManualMessage(editing.manual.field, form.body.trim());
        setData(d => ({ ...d, manual: d.manual.map(x => (x.field === res.data.message.field ? res.data.message : x)) }));
        if (onChangedRef.current) onChangedRef.current();
        setEditing(null);
        setSnackbar({ open: true, message: 'Message saved.', severity: 'success' });
    };
    const discard = async (key) => {
        setBusyKey(key);
        try {
            const res = await apiService.discardWaMessage(key);
            replaceMessage(res.data.message);
        } catch (err) {
            setSnackbar({ open: true, message: errText(err, 'That did not work. Please try again.'), severity: 'error' });
        } finally {
            setBusyKey('');
        }
    };

    if (loadError) return <Alert severity="error" action={<Button color="inherit" size="small" onClick={start}>Retry</Button>}>{loadError}</Alert>;
    if (!data) return <Box sx={{ display: 'flex', justifyContent: 'center', py: 8 }}><CircularProgress /></Box>;

    const shown = kind || (data.mode === 'api' ? 'auto' : 'manual');
    return (
        <Box sx={{ maxWidth: 1100 }}>
            <Typography variant="h6" sx={{ fontWeight: 700 }}>Message Templates</Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
                The WhatsApp messages your customers get. You can change the words of any of them.
            </Typography>
            <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1.5, alignItems: 'center', mb: 2.5 }}>
                <ToggleButtonGroup exclusive size="small" value={shown} onChange={(_, v) => v && setKind(v)} aria-label="Which messages">
                    <ToggleButton value="auto" sx={{ textTransform: 'none', px: 2, fontWeight: 600 }}>Sent by the app</ToggleButton>
                    <ToggleButton value="manual" sx={{ textTransform: 'none', px: 2, fontWeight: 600 }}>Sent by hand</ToggleButton>
                </ToggleButtonGroup>
                {shown === 'auto' && data.can_edit && (
                    <Button size="small" onClick={() => refresh()} disabled={syncing} sx={{ ...buttonSx, ml: { sm: 'auto' } }}
                        startIcon={syncing ? <CircularProgress size={16} /> : <RefreshIcon />}>Refresh from Meta</Button>
                )}
            </Box>

            {shown === 'auto' ? (
                <>
                    {!data.can_edit && <Alert severity="info" sx={{ mb: 2.5, borderRadius: '12px' }}>{data.blocked_reason}</Alert>}
                    {GROUPS.map(group => (
                        <Box key={group.title} sx={{ mb: 3 }}>
                            <Typography variant="subtitle2" component="h2" color="text.secondary" sx={{ mb: 1 }}>{group.title}</Typography>
                            <Box sx={{ display: 'grid', gap: 2, alignItems: 'start', gridTemplateColumns: { xs: 'minmax(0, 1fr)', lg: 'repeat(2, minmax(0, 1fr))' } }}>
                                {data.messages.filter(m => group.has(m.key)).map(m => (
                                    <MessageCard key={m.key} message={m} canEdit={data.can_edit} busy={busyKey === m.key}
                                        onEdit={() => setEditing({ message: m })} onDiscard={() => discard(m.key)} />
                                ))}
                            </Box>
                        </Box>
                    ))}
                    <Button onClick={() => setAdvanced(a => !a)} sx={buttonSx} aria-expanded={advanced}
                        endIcon={advanced ? <ExpandLessIcon /> : <ExpandMoreIcon />}>
                        All templates on your WhatsApp account
                    </Button>
                    <Collapse in={advanced} unmountOnExit><WhatsAppTemplatesManager /></Collapse>
                </>
            ) : (
                <>
                    <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
                        These open in WhatsApp for you to press Send. Changes work at once, with no review by Meta.
                    </Typography>
                    <Box sx={{ display: 'grid', gap: 2, alignItems: 'start', gridTemplateColumns: { xs: 'minmax(0, 1fr)', lg: 'repeat(2, minmax(0, 1fr))' } }}>
                        {data.manual.map(m => (
                            <Paper key={m.field} variant="outlined" sx={cardSx}>
                                <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5, mb: 1.5 }}>
                                    <Box sx={{ flex: 1, minWidth: 0 }}>
                                        <Typography variant="subtitle1" component="h3" sx={{ fontWeight: 700, lineHeight: 1.3 }}>{m.label}</Typography>
                                        <Typography variant="body2" color="text.secondary">{m.when}</Typography>
                                    </Box>
                                    <Button size="small" variant="outlined" startIcon={<EditIcon />} onClick={() => setEditing({ manual: m })}
                                        aria-label={`Edit ${m.label}`} sx={{ ...buttonSx, flexShrink: 0 }}>Edit</Button>
                                </Box>
                                <Bubble wording={{ body: m.text }} variables={m.variables} />
                            </Paper>
                        ))}
                    </Box>
                </>
            )}

            {editing && (
                <EditDialog {...editing} defaultLanguage={data.language} onClose={() => setEditing(null)}
                    onSave={editing.manual ? saveManual : saveMessage} />
            )}
        </Box>
    );
};

export default MessageTemplates;
