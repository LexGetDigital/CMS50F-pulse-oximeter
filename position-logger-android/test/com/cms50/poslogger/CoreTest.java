package com.cms50.poslogger;

/** Run on the PC by build.sh before packaging. */
public class CoreTest {
    private static void eq(String want, String got) {
        if (!want.equals(got)) throw new AssertionError("want <" + want + "> got <" + got + ">");
    }

    public static void main(String[] args) {
        eq("BACK", Core.posture(0.3f, 0.2f, 9.8f));
        eq("STOMACH", Core.posture(0.3f, 0.2f, -9.8f));
        eq("LEFT", Core.posture(-9.8f, 1, 1));
        eq("RIGHT", Core.posture(9.8f, 1, 1));
        eq("UPRIGHT", Core.posture(1, 9.8f, 1));
        eq("UNKNOWN", Core.posture(1, -9.8f, 1));
        eq("UNKNOWN", Core.posture(0, 0, 0));

        long ms = 946684800123L;  // 2000-01-01T00:00:00.123Z
        eq("pos_20000101_000000.csv", Core.fileName(ms));
        eq("2000-01-01T00:00:00.123Z,946684800123,5,7,0.5000,-1.0000,9.7500,BACK,88,3600\n",
                Core.row(ms, 5, 7, new float[] {0.5f, -1, 9.75f}, 88, 3600999L));
        // Unsynced clock, silent sensor, unknown battery: blanks in the same columns.
        String blank = Core.row(null, 5, 7, null, -1, null);
        eq(",,5,7,,,,,,\n", blank);
        eq("" + Core.HEADER.split(",", -1).length, "" + blank.split(",", -1).length);
        System.out.println("CoreTest OK");
    }
}
