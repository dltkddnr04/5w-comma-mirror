package com.nemesis.viewer;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.view.View;

final class RailIconView extends View {
    enum Icon { BACK, SETTINGS, INFO, CONNECTION, FULLSCREEN, MULTIVIEW }

    private final Paint stroke = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Icon icon;

    RailIconView(Context context, Icon icon, String label) {
        super(context);
        this.icon = icon;
        setContentDescription(label);
        setFocusable(true);
        stroke.setColor(0xffe4eaf0);
        stroke.setStyle(Paint.Style.STROKE);
        stroke.setStrokeWidth(1.65f);
        stroke.setStrokeCap(Paint.Cap.ROUND);
        stroke.setStrokeJoin(Paint.Join.ROUND);
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        float scale = Math.min(Math.min(getWidth(), getHeight()) / 36f,
                getResources().getDisplayMetrics().density);
        canvas.save();
        canvas.translate(getWidth() / 2f, getHeight() / 2f);
        canvas.scale(scale, scale);
        if (isPressed()) {
            stroke.setStyle(Paint.Style.FILL);
            stroke.setColor(0xff242d37);
            canvas.drawCircle(0, 0, 17, stroke);
            stroke.setStyle(Paint.Style.STROKE);
            stroke.setColor(0xffe4eaf0);
        }
        switch (icon) {
            case BACK:
                line(canvas, 6, 0, -7, 0);
                line(canvas, -7, 0, -1, -6);
                line(canvas, -7, 0, -1, 6);
                break;
            case SETTINGS:
                line(canvas, -8, -6, 8, -6);
                line(canvas, -8, 0, 8, 0);
                line(canvas, -8, 6, 8, 6);
                line(canvas, -2, -8, -2, -4);
                line(canvas, 3, -2, 3, 2);
                line(canvas, -4, 4, -4, 8);
                break;
            case INFO:
                canvas.drawCircle(0, 0, 8, stroke);
                line(canvas, 0, -1, 0, 4);
                canvas.drawPoint(0, -4, stroke);
                break;
            case CONNECTION:
                line(canvas, -8, -2, -5, -5);
                line(canvas, -5, -5, 5, -5);
                line(canvas, 5, -5, 8, -2);
                line(canvas, -5, 2, -3, 0);
                line(canvas, -3, 0, 3, 0);
                line(canvas, 3, 0, 5, 2);
                canvas.drawPoint(0, 5, stroke);
                break;
            case FULLSCREEN:
                for (int x : new int[]{-1, 1}) {
                    for (int y : new int[]{-1, 1}) {
                        line(canvas, x * 3, y * 8, x * 8, y * 8);
                        line(canvas, x * 8, y * 8, x * 8, y * 3);
                    }
                }
                break;
            case MULTIVIEW:
                canvas.drawRect(-9, -7, 9, 7, stroke);
                line(canvas, 2, -7, 2, 7);
                line(canvas, 2, -2, 9, -2);
                line(canvas, 2, 2, 9, 2);
                break;
        }
        canvas.restore();
    }

    private void line(Canvas canvas, float x1, float y1, float x2, float y2) {
        canvas.drawLine(x1, y1, x2, y2, stroke);
    }

    @Override protected void drawableStateChanged() {
        super.drawableStateChanged();
        invalidate();
    }
}
