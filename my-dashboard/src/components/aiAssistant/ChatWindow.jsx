import React, { useState, useRef, useEffect } from 'react';
import './ChatWindow.css';
import { formatTimeIndia } from '../../utils/dateTime';
import { assistantAPI } from '../../services/assistant';
import AssistantModelSwitch from './AssistantModelSwitch';
import { AssistantExportButton, AssistantMarkdown } from './AssistantMessageExtras';

const ChatWindow = ({ onClose, avatarPosition }) => {
  const [messages, setMessages] = useState([
    {
      id: 1,
      type: 'bot',
      text: "Hello! I'm RMW AI. I answer questions about RMW Eye: tool credits and renewals, AI usage and spend, your tasks, and where to find things in the dashboard.",
      timestamp: new Date()
    }
  ]);
  const [inputValue, setInputValue] = useState('');
  const [isTyping, setIsTyping] = useState(false);
  // Which AI answers (Claude or Gemini); admins can switch it for everyone.
  const [aiSettings, setAiSettings] = useState(null);
  const [showSwitch, setShowSwitch] = useState(false);
  const messagesEndRef = useRef(null);

  useEffect(() => {
    let cancelled = false;
    assistantAPI.getSettings()
      .then((data) => { if (!cancelled) setAiSettings(data); })
      .catch(() => {});   // the chat works without it; only the label and admin switch need it
    return () => { cancelled = true; };
  }, []);

  // Auto scroll to bottom
  const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  };

  useEffect(() => {
    scrollToBottom();
  }, [messages]);

  // Send the conversation to RMW AI (backend/routers/assistant_router.py).
  // Error notices stay on screen but are not sent back as part of the history.
  // `preset` is a suggestion's text; the Send button and Enter use the input box.
  const handleSendMessage = async (preset) => {
    const question = (typeof preset === 'string' ? preset : inputValue).trim();
    if (question === '' || isTyping) return;

    const userMessage = { id: `u-${Date.now()}`, type: 'user', text: question, timestamp: new Date() };
    // Round 9 (SEC-B6-24): only the last 20 turns - all the server uses - so a long
    // chat never sends megabytes of old answers (the request is now size-capped).
    const history = [...messages, userMessage]
      .filter((m) => !m.isError && !m.notSent)
      // An answer over the server's 40,000-character turn limit made every later
      // question a 422 (verifier, 2026-11-30) - send old answers cut to fit.
      .map((m) => ({ role: m.type === 'user' ? 'user' : 'assistant', content: String(m.text || '').slice(0, 40000) }))
      .slice(-20);

    setMessages((prev) => [...prev, userMessage]);
    setInputValue('');
    setIsTyping(true);
    try {
      const data = await assistantAPI.chat(history);
      if (data?.providerLabel) {
        setAiSettings((prev) => (prev ? { ...prev, provider: data.provider, providerLabel: data.providerLabel, model: data.model } : prev));
      }
      setMessages((prev) => [
        ...prev,
        {
          id: `b-${Date.now()}`,
          type: 'bot',
          text: data?.reply || "I don't have an answer for that.",
          exportParams: data?.export || null,   // Usage & Spend filters behind this answer: its Excel download
          timestamp: new Date(),
        },
      ]);
    } catch (error) {
      const detail = error?.response?.data?.detail;
      // Round 9 (BUG-F4-05): the question that failed (e.g. too long -> 400) stays on
      // screen but is never re-sent - it used to ride along in every later request,
      // so every new question failed too.
      setMessages((prev) => [
        ...prev.map((m) => (m.id === userMessage.id ? { ...m, notSent: true } : m)),
        {
          id: `e-${Date.now()}`,
          type: 'bot',
          isError: true,
          text: typeof detail === 'string' && detail ? detail : 'RMW AI could not answer right now. Please try again.',
          timestamp: new Date(),
        },
      ]);
    } finally {
      setIsTyping(false);
    }
  };

  // Handle key press
  const handleKeyPress = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSendMessage();
    }
  };

  // Quick suggestions
  const quickSuggestions = [
    'How many Kling credits are left?',
    'Which tools renew in the next 30 days?',
    'What did we spend on AI tools in the last 30 days?',
    'What are my open tasks?'
  ];

  const handleSuggestionClick = (suggestion) => {
    handleSendMessage(suggestion);
  };

  return (
    <div className="chat-window-overlay">
      <div 
        className="chat-window"
        style={{
          bottom: `${window.innerHeight - avatarPosition.y + 10}px`,
          left: `${avatarPosition.x}px`
        }}
      >
        {/* Header */}
        <div className="chat-header">
          <div className="chat-header-info">
            <div className="chat-avatar">
              <svg viewBox="0 0 24 24" fill="currentColor">
                <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8z"/>
                <circle cx="12" cy="12" r="3"/>
              </svg>
            </div>
            <div>
              <h3>RMW AI</h3>
              <span className="status">
                Answers about RMW Eye{aiSettings?.providerLabel ? ` · ${aiSettings.providerLabel}` : ''}
              </span>
            </div>
          </div>
          {aiSettings?.canManage && (
            <button
              type="button"
              className={`close-chat-btn${showSwitch ? ' is-active' : ''}`}
              onClick={() => setShowSwitch((open) => !open)}
              aria-label="Choose the AI for RMW AI"
              aria-expanded={showSwitch}
              title="Choose the AI (admins)"
            >
              <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                <path d="M19.14 12.94c.04-.31.06-.62.06-.94s-.02-.63-.06-.94l2.03-1.58a.5.5 0 0 0 .12-.64l-1.92-3.32a.5.5 0 0 0-.61-.22l-2.39.96a7.03 7.03 0 0 0-1.62-.94l-.36-2.54A.5.5 0 0 0 13.9 2h-3.84a.5.5 0 0 0-.49.42l-.36 2.54c-.59.24-1.13.56-1.62.94l-2.39-.96a.5.5 0 0 0-.61.22L2.67 8.48a.5.5 0 0 0 .12.64l2.03 1.58c-.04.31-.07.63-.07.94s.03.63.07.94l-2.03 1.58a.5.5 0 0 0-.12.64l1.92 3.32c.13.22.39.3.61.22l2.39-.96c.49.38 1.03.7 1.62.94l.36 2.54c.05.24.25.42.49.42h3.84c.24 0 .45-.18.49-.42l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.48 0 .61-.22l1.92-3.32a.5.5 0 0 0-.12-.64l-2.03-1.58zM12 15.6a3.6 3.6 0 1 1 0-7.2 3.6 3.6 0 0 1 0 7.2z"/>
              </svg>
            </button>
          )}
          <button type="button" className="close-chat-btn" onClick={onClose} aria-label="Close RMW AI">
            <svg viewBox="0 0 24 24" fill="currentColor">
              <path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/>
            </svg>
          </button>
        </div>

        {showSwitch && aiSettings?.canManage && (
          <AssistantModelSwitch
            key={`${aiSettings.updatedAt || 'default'}-${aiSettings.provider}`}
            settings={aiSettings}
            onClose={() => setShowSwitch(false)}
            onSaved={(data) => {
              setAiSettings(data);
              setShowSwitch(false);
              setMessages((prev) => [
                ...prev,
                {
                  id: `s-${Date.now()}`,
                  type: 'bot',
                  isError: true,   // a notice: shown, never sent back as history
                  isNotice: true,
                  text: `RMW AI now answers with ${data.providerLabel} (${data.model}) for everyone.`,
                  timestamp: new Date(),
                },
              ]);
            }}
          />
        )}

        {/* Messages */}
        <div className="chat-messages">
          {messages.map((message) => (
            <div
              key={message.id}
              className={`chat-message ${message.type === 'user' ? 'user-message' : 'bot-message'}${message.isNotice ? ' notice-message' : message.isError ? ' error-message' : ''}`}
            >
              <div className="message-content">
                {message.type === 'user' || message.isError ? (
                  <p>{message.text}</p>
                ) : (
                  <div className="message-markdown">
                    <AssistantMarkdown text={message.text} />
                    <AssistantExportButton exportParams={message.exportParams} />
                  </div>
                )}
                <span className="message-time">
                  {formatTimeIndia(message.timestamp)}
                </span>
              </div>
            </div>
          ))}

          {isTyping && (
            <div className="chat-message bot-message">
              <div className="message-content typing-indicator">
                <span></span>
                <span></span>
                <span></span>
              </div>
            </div>
          )}

          <div ref={messagesEndRef} />
        </div>

        {/* Quick Suggestions */}
        {messages.length === 1 && (
          <div className="quick-suggestions">
            <p className="quick-suggestions-label">Try asking</p>
            {quickSuggestions.map((suggestion, index) => (
              <button
                key={index}
                type="button"
                className="suggestion-chip"
                disabled={isTyping}
                onClick={() => handleSuggestionClick(suggestion)}
              >
                {suggestion}
              </button>
            ))}
          </div>
        )}

        {/* Input */}
        <div className="chat-input-container">
          <input
            type="text"
            className="chat-input"
            placeholder="Type your message..."
            value={inputValue}
            onChange={(e) => setInputValue(e.target.value)}
            onKeyPress={handleKeyPress}
            maxLength={4000} /* round 9 (BUG-F4-05): the server limit (MAX_MESSAGE_CHARS) */
          />
          <button
            type="button"
            aria-label="Send"
            className="send-btn"
            onClick={handleSendMessage}
            disabled={inputValue.trim() === '' || isTyping}
          >
            <svg viewBox="0 0 24 24" fill="currentColor">
              <path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z"/>
            </svg>
          </button>
        </div>
      </div>
    </div>
  );
};

export default ChatWindow;
