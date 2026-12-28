import React from 'react';
import { render, screen, fireEvent, waitFor, within, act } from '@testing-library/react';
import MessageTemplates from './MessageTemplates';

const mockApi = {
    fetchWaMessages: jest.fn(), submitWaMessage: jest.fn(), discardWaMessage: jest.fn(),
    saveWaManualMessage: jest.fn(), syncWhatsAppTemplates: jest.fn(), fetchWhatsAppTemplates: jest.fn(),
};
const mockSnackbar = jest.fn();
const mockContext = { apiService: mockApi, setSnackbar: mockSnackbar };
jest.mock('../context/AppContext.js', () => ({ useAppContext: () => mockContext }));

const wording = (body, extra = {}) => ({
    header: '', body, footer: '', buttons: [], unsupported: [], name: 'payment_confirmation', language: 'en',
    category: 'UTILITY', status: 'APPROVED', rejected_reason: null, ...extra,
});
const message = (extra = {}) => ({
    key: 'payment_paid', label: 'Payment received', when: 'When a payment is marked as paid', category: 'UTILITY',
    fixed_order: false, button_variables: [],
    variables: [{ key: 'customer_name', label: 'Customer name', required: true }, { key: 'amount', label: 'Amount', required: true }],
    sample_values: { customer_name: 'Ali', amount: '25.00' },
    default: { header: null, body: 'Dear {customer_name}, we got {amount}. Thanks!', footer: null, buttons: [] },
    current: wording('Hi {customer_name}, paid {amount} ok.'), pending: null, ...extra,
});
const manual = [{
    field: 'deeplink_msg_payment', label: 'Payment received', when: 'The WhatsApp button', default: 'Dear {customer_name}.',
    text: 'Dear {customer_name}.', variables: [{ key: 'customer_name', label: 'Customer name', required: false }],
}];
const payload = (messages, extra = {}) => ({ data: {
    mode: 'api', language: 'en', can_edit: true, blocked_reason: null, messages, manual, ...extra,
} });

beforeEach(() => {
    Object.values(mockApi).forEach(f => f.mockReset());
    mockSnackbar.mockReset();
    mockApi.syncWhatsAppTemplates.mockResolvedValue({ data: {} });
});

const openEditor = async () => {
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Payment received' }));
    return screen.findByRole('dialog');
};

test('shows the current wording with variables by name, without asking Meta', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    render(<MessageTemplates />);
    expect(await screen.findByText('In use')).toBeInTheDocument();
    const card = screen.getByTestId('message-payment_paid');
    expect(within(card).getByText('Customer name')).toBeInTheDocument();
    expect(card).toHaveTextContent('Hi Customer name, paid Amount ok.');
    expect(mockApi.syncWhatsAppTemplates).not.toHaveBeenCalled();
});

test('sends a new wording and keeps showing the current one', async () => {
    const onChanged = jest.fn();
    const next = message({ pending: wording('Hello {customer_name}, {amount} received.', { status: 'PENDING', name: 'n2' }) });
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    mockApi.submitWaMessage.mockResolvedValue({ data: { message: next } });
    render(<MessageTemplates onChanged={onChanged} />);
    const dialog = await openEditor();
    const send = within(dialog).getByRole('button', { name: 'Send to Meta' });
    expect(send).toBeDisabled();
    const body = within(dialog).getByLabelText('Message');
    fireEvent.change(body, { target: { value: 'Hello {customer_name}.' } });
    expect(within(dialog).getByText('Missing variable {amount}')).toBeInTheDocument();
    expect(send).toBeDisabled();
    fireEvent.change(body, { target: { value: 'Hello {customer_name}, {amount} received.' } });
    expect(dialog).toHaveTextContent('Hello Ali, 25.00 received.');
    fireEvent.click(send);
    await waitFor(() => expect(mockApi.submitWaMessage).toHaveBeenCalledWith('payment_paid', {
        language: 'en', header: null, body: 'Hello {customer_name}, {amount} received.', footer: null, buttons: [],
    }));
    const card = screen.getByTestId('message-payment_paid');
    expect(await within(card).findByText('Your new wording')).toBeInTheDocument();
    expect(card).toHaveTextContent('Hi Customer name, paid Amount ok.');
    expect(within(card).getByText(/until Meta approves this one/)).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
});

test('tapping a variable adds it, and Arabic text is sent as Arabic', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    mockApi.submitWaMessage.mockResolvedValue({ data: { message: message() } });
    render(<MessageTemplates />);
    const dialog = await openEditor();
    const body = within(dialog).getByLabelText('Message');
    expect(body).toHaveAttribute('dir', 'auto');
    fireEvent.change(body, { target: { value: 'مرحبا {customer_name}، وصلنا  شكرا' } });
    body.setSelectionRange(31, 31);
    fireEvent.select(body);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add Amount' }));
    expect(body.value).toContain('{amount}');
    expect(within(dialog).getByText('Arabic')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Meta' }));
    await waitFor(() => expect(mockApi.submitWaMessage).toHaveBeenCalled());
    expect(mockApi.submitWaMessage.mock.calls[0][1].language).toBe('ar');
});

test('a refusal keeps the dialog and the text', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    mockApi.submitWaMessage.mockRejectedValue({ response: { data: { error: 'Too many templates.' } } });
    render(<MessageTemplates />);
    const dialog = await openEditor();
    fireEvent.change(within(dialog).getByLabelText('Message'), { target: { value: 'Yo {customer_name}, {amount} ok.' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Meta' }));
    expect(await within(dialog).findByText('Too many templates.')).toBeInTheDocument();
    expect(within(dialog).getByLabelText('Message')).toHaveValue('Yo {customer_name}, {amount} ok.');
});

test('a rejected wording shows why, opens for correction and can be dropped', async () => {
    const pending = wording('Bad {customer_name} {amount} text.', { status: 'REJECTED', rejected_reason: 'Add words between them.' });
    mockApi.fetchWaMessages.mockResolvedValue(payload([message({ pending })]));
    mockApi.discardWaMessage.mockResolvedValue({ data: { message: message() } });
    render(<MessageTemplates />);
    expect(await screen.findByText('Add words between them.')).toBeInTheDocument();
    expect(screen.getByText(/Customers still get the current text/)).toBeInTheDocument();
    const dialog = await openEditor();
    expect(within(dialog).getByLabelText('Message')).toHaveValue('Bad {customer_name} {amount} text.');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Keep the current text' }));
    await waitFor(() => expect(screen.queryByText('Your new wording')).not.toBeInTheDocument());
    expect(mockApi.discardWaMessage).toHaveBeenCalledWith('payment_paid');
});

test('asks Meta on opening and again while a wording is in review', async () => {
    jest.useFakeTimers();
    try {
        const pending = wording('New {customer_name} {amount} text.', { status: 'PENDING' });
        mockApi.fetchWaMessages.mockResolvedValue(payload([message({ pending })]));
        const { unmount } = render(<MessageTemplates />);
        await act(async () => { await jest.advanceTimersByTimeAsync?.(0); });
        await waitFor(() => expect(mockApi.syncWhatsAppTemplates).toHaveBeenCalledTimes(1));
        await act(async () => { jest.advanceTimersByTime(30000); });
        await waitFor(() => expect(mockApi.syncWhatsAppTemplates).toHaveBeenCalledTimes(2));
        unmount();
        jest.advanceTimersByTime(60000);
        expect(mockApi.syncWhatsAppTemplates).toHaveBeenCalledTimes(2);
    } finally {
        jest.useRealTimers();
    }
});

test('warns about parts the editor cannot keep', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message({ current: wording('Hi {customer_name}, {amount} ok.', { unsupported: ['the picture at the top'] }) })]));
    render(<MessageTemplates />);
    expect(await openEditor()).toHaveTextContent('Your current template also has the picture at the top.');
});

test('hand-sent texts save at once; automatic ones need the connection', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message({ current: null })],
        { mode: 'deeplink', can_edit: false, blocked_reason: 'Connect WhatsApp first.' }));
    mockApi.saveWaManualMessage.mockResolvedValue({ data: { message: { ...manual[0], text: 'Hey {customer_name}!' } } });
    render(<MessageTemplates />);
    const dialog = await openEditor();
    fireEvent.change(within(dialog).getByLabelText('Message'), { target: { value: 'Hey {balance}!' } });
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText('Message'), { target: { value: 'Hey {customer_name}!' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mockApi.saveWaManualMessage).toHaveBeenCalledWith('deeplink_msg_payment', 'Hey {customer_name}!'));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Sent by the app' }));
    expect(screen.getByText('Connect WhatsApp first.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Edit Payment received' })).toBeDisabled();
    expect(mockApi.syncWhatsAppTemplates).not.toHaveBeenCalled();
});
