import React from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { useAppContext } from '../../context/AppContext';
import InboxView from './InboxView';

jest.mock('../../context/AppContext', () => ({ useAppContext: jest.fn() }));
jest.mock('./WhatsAppConnectionBanner', () => () => null);
jest.mock('./ConversationList', () => ({ onSearchChange, onFilterChange, onSelect }) => (
    <div>
        <input aria-label="Search" onChange={e => onSearchChange(e.target.value)} />
        <button onClick={() => onFilterChange('attention')}>Attention</button>
        <button onClick={() => onSelect(2)}>Next chat</button>
    </div>
));
jest.mock('./ChatThread', () => ({ conversation, onReply, children }) => (
    <div>
        <button onClick={() => onReply({ id: 42 })}>Reply in chat {conversation.id}</button>
        {children}
    </div>
));

test('list edits preserve the active reply and polling refreshes the current list after marking read', async () => {
    jest.useFakeTimers();
    const apiService = {
        fetchInboxConversations: jest.fn().mockResolvedValue({ data: { conversations: [] } }),
        fetchInboxMessages: jest.fn().mockImplementation(async id => ({
            data: { conversation: { id, unread_count: 0 }, messages: [] },
        })),
        markInboxRead: jest.fn().mockResolvedValue({}),
    };
    useAppContext.mockReturnValue({ apiService });
    const tick = ms => act(async () => { jest.advanceTimersByTime(ms); });
    const { unmount } = render(<InboxView openConversationId={1}
        renderComposer={({ replyTo }) => <span>{replyTo ? 'Reply selected' : 'No reply'}</span>} />);
    try {
        await tick(0);
        fireEvent.click(screen.getByText('Reply in chat 1'));
        fireEvent.change(screen.getByLabelText('Search'), { target: { value: 'alice' } });
        fireEvent.click(screen.getByText('Attention'));
        await tick(300);
        expect(apiService.fetchInboxMessages).toHaveBeenCalledTimes(1);
        expect(screen.getByText('Reply selected')).toBeTruthy();
        expect(apiService.fetchInboxConversations).toHaveBeenLastCalledWith({ filter: 'attention', q: 'alice' });

        apiService.fetchInboxConversations.mockClear();
        apiService.fetchInboxMessages.mockResolvedValueOnce({
            data: { conversation: { id: 1, unread_count: 1 }, messages: [] },
        });
        await tick(4700);
        expect(apiService.markInboxRead).toHaveBeenCalledWith(1);
        expect(apiService.fetchInboxConversations).toHaveBeenCalledWith({ filter: 'attention', q: 'alice' });
        fireEvent.click(screen.getByText('Next chat'));
        await tick(0);
        expect(screen.getByText('Reply in chat 2')).toBeTruthy();
        expect(screen.getByText('No reply')).toBeTruthy();
    } finally {
        unmount();
        jest.useRealTimers();
    }
});


test('hidden inbox polls pause and visibility refreshes once with listener cleanup', async () => {
    jest.useFakeTimers();
    const hidden = jest.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    const apiService = {
        fetchInboxConversations: jest.fn().mockResolvedValue({ data: { conversations: [] } }),
        fetchInboxMessages: jest.fn().mockResolvedValue({
            data: { conversation: { id: 1, unread_count: 0 }, messages: [] },
        }),
    };
    useAppContext.mockReturnValue({ apiService });
    const { unmount } = render(<InboxView openConversationId={1} />);
    try {
        await act(async () => { jest.advanceTimersByTime(0); });
        apiService.fetchInboxConversations.mockClear();
        apiService.fetchInboxMessages.mockClear();
        hidden.mockReturnValue(true);
        await act(async () => {
            document.dispatchEvent(new Event('visibilitychange'));
            jest.advanceTimersByTime(20000);
        });
        expect(apiService.fetchInboxConversations).not.toHaveBeenCalled();
        expect(apiService.fetchInboxMessages).not.toHaveBeenCalled();
        hidden.mockReturnValue(false);
        await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
        expect(apiService.fetchInboxConversations).toHaveBeenCalledTimes(1);
        expect(apiService.fetchInboxMessages).toHaveBeenCalledTimes(1);
        unmount();
        await act(async () => {
            document.dispatchEvent(new Event('visibilitychange'));
            jest.advanceTimersByTime(20000);
        });
        expect(apiService.fetchInboxConversations).toHaveBeenCalledTimes(1);
        expect(apiService.fetchInboxMessages).toHaveBeenCalledTimes(1);
    } finally {
        unmount();
        hidden.mockRestore();
        jest.useRealTimers();
    }
});
