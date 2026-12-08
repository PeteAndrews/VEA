import { endStudySession } from "./api";
import { logout } from "./authSlice";
import { resetAi } from "./aiSlice";
import { resetConversation } from "./conversationSlice";
import { resetJudgement } from "./judgementSlice";
import { resetLevelAi } from "./levelAiSlice";
import { clearMarking } from "./markingSlice";
import { resetStudy } from "./studySlice";

export function logoutStudy() {
  return async (dispatch) => {
    try {
      await endStudySession();
    } catch {
      // The cookie and local state are cleared even if the request fails.
    }
    dispatch(resetStudy());
    dispatch(logout());
    dispatch(resetAi());
    dispatch(resetLevelAi());
    dispatch(resetConversation());
    dispatch(clearMarking());
    dispatch(resetJudgement());
  };
}
