#import <Cocoa/Cocoa.h>

// 显示测试传入的数字；整个窗口只有白色背景和数字标签。
int main(int argc, const char *argv[]) {
    if (argc != 2) return 1;
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(80, 120, 480, 210)
            styleMask:NSWindowStyleMaskTitled backing:NSBackingStoreBuffered defer:NO];
        window.title = @"MiniClaude test window";
        window.backgroundColor = NSColor.whiteColor;
        NSTextField *label = [NSTextField labelWithString:[NSString stringWithUTF8String:argv[1]]];
        label.frame = NSMakeRect(0, 45, 480, 115);
        label.alignment = NSTextAlignmentCenter;
        label.textColor = NSColor.blackColor;
        label.font = [NSFont monospacedDigitSystemFontOfSize:78 weight:NSFontWeightBold];
        [window.contentView addSubview:label];
        [window orderFrontRegardless];
        [app run];
    }
}
