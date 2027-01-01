import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RunLivePreview } from '@/components/RunLivePreview';
import { loadLanguage, setLanguage } from '@/lib/i18n';

afterEach(() => setLanguage(''));

describe('RunLivePreview', () => {
  it('renders null when image is missing', () => {
    const { container } = render(<RunLivePreview preview={{ window: 'Chrome' }} live />);
    expect(container.firstChild).toBeNull();
  });

  it('renders compact card, toggles enlarged view on click, and handles dismiss', () => {
    const onDismiss = vi.fn();
    const { container } = render(
      <RunLivePreview
        preview={{ image: 'data:image/png;base64,abc', window: 'Chrome' }}
        live
        onDismiss={onDismiss}
      />,
    );

    const card = container.querySelector('[data-run-live-preview]') as HTMLElement;
    expect(card).toHaveAttribute('data-expanded', 'false');
    expect(card.className).toContain('w-[200px]');
    expect(screen.getByText('Chrome')).toBeInTheDocument();
    expect(container.querySelector('[data-live-dot="true"]')).toBeInTheDocument();

    const toggleBtn = screen.getByRole('button', { name: /enlarge chrome preview/i });
    fireEvent.click(toggleBtn);
    expect(card).toHaveAttribute('data-expanded', 'true');
    expect(card.className).toContain('w-[420px]');

    const dismissBtn = screen.getByRole('button', { name: /dismiss preview/i });
    fireEvent.click(dismissBtn);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it('positions click reticle accurately for normalized coordinates and renders drag line', () => {
    render(
      <RunLivePreview
        preview={{
          image: 'data:image/png;base64,abc',
          window: 'Chrome',
          point: { x: 412, y: 280, from_x: 100, from_y: 200 },
        }}
        live={false}
      />,
    );

    const reticle = screen.getByTestId('preview-reticle');
    expect(reticle).toHaveStyle({ left: '41.2%', top: '28%' });

    const origin = screen.getByTestId('preview-drag-origin');
    expect(origin).toHaveStyle({ left: '10%', top: '20%' });

    const line = screen.getByTestId('preview-drag-line').querySelector('line');
    expect(line).toHaveAttribute('x1', '10');
    expect(line).toHaveAttribute('y1', '20');
    expect(line).toHaveAttribute('x2', '41.2');
    expect(line).toHaveAttribute('y2', '28');
  });

  it('positions click reticle accurately for pixel coordinates when normalized is false', () => {
    render(
      <RunLivePreview
        preview={{
          image: 'data:image/png;base64,abc',
          tool: 'click_in_window',
          width: 1280,
          height: 800,
          point: { x: 640, y: 200, normalized: false },
        }}
        live
      />,
    );

    expect(screen.getByText('click in window')).toBeInTheDocument();
    const reticle = screen.getByTestId('preview-reticle');
    expect(reticle).toHaveStyle({ left: '50%', top: '25%' });
  });

  it('exposes an interactive header expand/shrink button with touch-friendly mobile hit targets and localized fallback title', async () => {
    await loadLanguage('es');
    setLanguage('es');
    const onDismiss = vi.fn();
    const { container } = render(
      <RunLivePreview
        preview={{ image: 'data:image/png;base64,abc' }}
        live
        onDismiss={onDismiss}
      />,
    );

    expect(screen.getByText('Vista previa de pantalla')).toBeInTheDocument();
    const card = container.querySelector('[data-run-live-preview]') as HTMLElement;
    const headerExpandBtn = screen.getByRole('button', { name: 'Ampliar vista previa' });
    expect(headerExpandBtn).toHaveAttribute('aria-expanded', 'false');
    expect(headerExpandBtn.className).toContain('h-9 w-9');
    expect(headerExpandBtn.className).toContain('md:h-5 md:w-5');

    const dismissBtn = screen.getByRole('button', { name: 'Ocultar vista previa' });
    expect(dismissBtn.className).toContain('h-9 w-9');
    expect(dismissBtn.className).toContain('md:h-5 md:w-5');

    fireEvent.click(headerExpandBtn);
    expect(card).toHaveAttribute('data-expanded', 'true');
    const headerShrinkBtn = screen.getByRole('button', { name: 'Reducir vista previa' });
    expect(headerShrinkBtn).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(headerShrinkBtn);
    expect(card).toHaveAttribute('data-expanded', 'false');
  });
});
