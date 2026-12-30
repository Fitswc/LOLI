// Tiny Win32 story for Wine tests. Each scene has a distinct background.
#include <windows.h>
#include <mmsystem.h>
#include <stdio.h>
#include <string.h>
#include <wchar.h>

enum { TITLE, PIER, SIGNAL, CHOICE, BOAT, LIGHT, SAVED, LOADED_BOAT, LOADED_LIGHT, FAILED };
static const struct { COLORREF sky; const char *text; } scenes[] = {
    { RGB(32,48,96),   "The Last Ferry\nEnter to begin     L to load     Q to quit" },
    { RGB(24,96,128),  "The last ferry drifted away without me.\nEnter to continue" },
    { RGB(104,56,136), "A light blinked twice from the island.\nEnter to continue     Backspace to reread" },
    { RGB(128,72,24),  "How should I answer?\n1   Row across     2   Flash my lantern" },
    { RGB(16,96,72),   "I rowed until the island filled the sky.\nS to save     Q to quit" },
    { RGB(144,48,72),  "I flashed my lantern. The ferry turned back.\nS to save     Q to quit" },
    { RGB(72,96,24),   "Saved.\nQ to quit" },
    { RGB(16,128,104), "Loaded. I rowed until the island filled the sky.\nQ to quit" },
    { RGB(176,64,112), "Loaded. I flashed my lantern. The ferry turned back.\nQ to quit" },
    { RGB(152,16,16),  "Save missing or unavailable.\nQ to quit" }
};

static int slot(int page) {
    wchar_t path[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", path, MAX_PATH);
    if (!n || n + ARRAYSIZE(L"\\LOLI-Story.sav") > MAX_PATH || wcsncmp(path, L"C:\\", 3))
        return FAILED;
    wcscat(path, L"\\LOLI-Story.sav");
    FILE *file = _wfopen(path, page == TITLE ? L"rb" : L"wb");
    if (!file) return FAILED;
    int result = FAILED;
    if (page == TITLE) {
        int choice = fgetc(file);
        if (choice == '1') result = LOADED_BOAT;
        if (choice == '2') result = LOADED_LIGHT;
    } else if (fputc(page == BOAT ? '1' : '2', file) != EOF) {
        result = SAVED;
    }
    return fclose(file) == 0 ? result : FAILED;
}

static LRESULT CALLBACK story(HWND window, UINT msg, WPARAM key, LPARAM info) {
    static int page = TITLE;
    if (msg == WM_KEYDOWN && !(info & (1L << 30))) {
        if (key == 'Q' || key == VK_ESCAPE) return DestroyWindow(window);
        if (key == VK_RETURN && page < CHOICE) ++page;
        else if (key == VK_BACK && page > TITLE && page <= CHOICE) --page;
        else if (page == CHOICE && (key == '1' || key == '2')) page = key == '1' ? BOAT : LIGHT;
        else if ((key == 'S' && (page == BOAT || page == LIGHT)) ||
                 (key == 'L' && page == TITLE)) page = slot(page);
        InvalidateRect(window, NULL, FALSE);
        return 0;
    }
    if (msg == WM_PAINT) {
        PAINTSTRUCT ps;
        HDC dc = BeginPaint(window, &ps);
        RECT box;
        GetClientRect(window, &box);
        SetDCBrushColor(dc, scenes[page].sky);
        FillRect(dc, &box, GetStockObject(DC_BRUSH));
        int x = box.right * 3 / 4, y = box.bottom / 4, r = box.bottom / 12;
        SelectObject(dc, GetStockObject(NULL_PEN));
        Ellipse(dc, x-r, y-r, x+r, y+r);
        box.top = box.bottom * 2 / 3;
        HFONT font = CreateFontA(-box.bottom / 24, 0, 0, 0, FW_NORMAL, 0, 0, 0,
                                DEFAULT_CHARSET, 0, 0, 0, FF_SWISS, "Arial");
        HGDIOBJ old = SelectObject(dc, font);
        SetBkMode(dc, TRANSPARENT);
        SetTextColor(dc, RGB(255,255,255));
        DrawTextA(dc, scenes[page].text, -1, &box, DT_CENTER | DT_WORDBREAK);
        SelectObject(dc, old);
        DeleteObject(font);
        EndPaint(window, &ps);
        return 0;
    }
    if (msg == WM_DESTROY) { PostQuitMessage(0); return 0; }
    return DefWindowProcA(window, msg, key, info);
}

int WINAPI WinMain(HINSTANCE app, HINSTANCE prev, LPSTR args, int show) {
    (void)prev; (void)show;
    if (!strcmp(args, "--test-audio") &&
        !PlaySoundA("C:\\Game\\test.wav", NULL, SND_FILENAME | SND_NODEFAULT | SND_ASYNC | SND_LOOP))
        return 3;
    if (strcmp(args, "--check-game-cwd") == 0) {
        wchar_t cwd[MAX_PATH];
        DWORD len = GetCurrentDirectoryW(MAX_PATH, cwd);
        if (!len || len >= MAX_PATH || _wcsicmp(cwd, L"C:\\Game")) return 2;
    }
    WNDCLASSA cls = { .lpfnWndProc = story, .hInstance = app, .lpszClassName = "LOLIStory" };
    if (!RegisterClassA(&cls) ||
        !CreateWindowA(cls.lpszClassName, "The Last Ferry", WS_POPUP | WS_VISIBLE,
                       0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN),
                       NULL, NULL, app, NULL)) return 1;
    MSG event;
    int status;
    while ((status = GetMessageA(&event, NULL, 0, 0)) > 0) DispatchMessageA(&event);
    return status < 0;
}
