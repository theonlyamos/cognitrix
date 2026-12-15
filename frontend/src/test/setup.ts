import '@testing-library/jest-dom/vitest';
import { afterEach } from 'vitest';
import { forgetSharedAnswers } from '@/lib/serverChanges';

// Answers shared between parts of a page (lib/sharedGet.ts) never carry over
// to the next test. Imported from the module that has no imports of its own,
// so this file doesn't load the API client ahead of a test's mock of it.
afterEach(() => forgetSharedAnswers());
