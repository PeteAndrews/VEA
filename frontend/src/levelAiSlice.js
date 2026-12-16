import { createAsyncThunk, createSlice } from "@reduxjs/toolkit";
import { getAiInterpretations, runLevelAiCheck, updateAiInterpretation } from "./api";
import { launchAssistant } from "./conversationSlice";
import { setTentativeLevel } from "./judgementSlice";
import { restoreWalkthroughCheckpoint } from "./walkthrough/checkpointAction";
import { selectInteractionStage } from "./stage";

export const loadLevelAiInterpretation = createAsyncThunk(
  "levelAi/load",
  async ({ markingSessionId, assessmentId, candidateId }) => {
    const payload = await getAiInterpretations(markingSessionId, assessmentId, candidateId);
    return payload.level_interpretation;
  }
);

export const runLevelCheck = createAsyncThunk(
  "levelAi/runCheck",
  async ({ markingSessionId, assessmentId, candidateId }, { getState, rejectWithValue }) => {
    const token = getState().levelAi.checkToken || 0;
    const stage = selectInteractionStage(getState());
    const lastAction = getState().judgement.lastAction;
    const payload = await runLevelAiCheck(markingSessionId, assessmentId, candidateId, {
      stage,
      last_action: lastAction,
    });
    if (payload?.stale || (getState().levelAi.checkToken || 0) !== token) {
      return rejectWithValue({ stale: true });
    }
    return payload;
  }
);

export const setLevelInterventionStatus = createAsyncThunk(
  "levelAi/setStatus",
  async ({ markingSessionId, assessmentId, candidateId, aiId, status }) =>
    updateAiInterpretation(markingSessionId, assessmentId, candidateId, aiId, status)
);

const levelAiSlice = createSlice({
  name: "levelAi",
  initialState: {
    interpretation: null,
    checking: false,
    checkingLevel: null,
    checkToken: 0,
    activeCard: false,
    status: "idle",
    error: null,
  },
  reducers: {
    showLevelInterventionCard(state) {
      state.activeCard = true;
    },
    clearLevelInterventionCard(state) {
      state.activeCard = false;
    },
    beginLevelCheck(state, action) {
      state.checkToken = (state.checkToken || 0) + 1;
      state.checkingLevel = action.payload;
      state.interpretation = null;
      state.activeCard = false;
      state.error = null;
      state.checking = true;
    },
    clearLevelInterpretation(state) {
      state.checkToken = (state.checkToken || 0) + 1;
      state.checkingLevel = null;
      state.interpretation = null;
      state.activeCard = false;
      state.checking = false;
      state.error = null;
    },
    resetLevelAi(state) {
      state.checkToken = (state.checkToken || 0) + 1;
      state.checkingLevel = null;
      state.interpretation = null;
      state.checking = false;
      state.activeCard = false;
      state.status = "idle";
      state.error = null;
    },
  },
  extraReducers: (builder) => {
    builder
      .addCase(restoreWalkthroughCheckpoint, (_state, action) => action.payload.levelAi)
      .addCase(loadLevelAiInterpretation.pending, (state) => {
        state.status = "loading";
        state.error = null;
      })
      .addCase(loadLevelAiInterpretation.fulfilled, (state, action) => {
        state.status = "succeeded";
        if (state.checking) return;
        state.interpretation = action.payload;
        if (action.payload?.status === "pending") {
          state.activeCard = true;
        }
      })
      .addCase(loadLevelAiInterpretation.rejected, (state, action) => {
        state.status = "failed";
        state.error = action.error.message;
      });

    builder
      .addCase(runLevelCheck.pending, (state) => {
        state.checking = true;
        state.error = null;
      })
      .addCase(runLevelCheck.fulfilled, (state, action) => {
        if (state.checkingLevel != null && action.payload?.level !== state.checkingLevel) {
          return;
        }
        state.checking = false;
        state.interpretation = action.payload;
        if (action.payload.status === "error") {
          state.error = action.payload.error || "Level check failed.";
          return;
        }
        state.error = null;
        if (action.payload.status === "pending") {
          state.activeCard = true;
        }
      })
      .addCase(runLevelCheck.rejected, (state, action) => {
        if (action.payload?.stale) return;
        state.checking = false;
        state.error = action.error.message;
      });

    builder
      .addCase(setTentativeLevel.pending, (state, action) => {
        if (action.meta.arg.level == null) {
          state.checkToken = (state.checkToken || 0) + 1;
          state.checkingLevel = null;
          state.interpretation = null;
          state.activeCard = false;
          state.checking = false;
          state.error = null;
          return;
        }
        state.checkToken = (state.checkToken || 0) + 1;
        state.checkingLevel = action.meta.arg.level;
        state.interpretation = null;
        state.activeCard = false;
        state.error = null;
        state.checking = true;
      })
      .addCase(setTentativeLevel.rejected, (state) => {
        state.checking = false;
      });

    builder.addCase(setLevelInterventionStatus.fulfilled, (state, action) => {
      state.interpretation = action.payload;
      if (action.payload.status === "dismissed") {
        state.activeCard = false;
      }
    });

    builder.addCase(launchAssistant.fulfilled, (state, action) => {
      const context = action.payload.active_context;
      if (context?.source === "explore_level" && state.interpretation) {
        state.interpretation = { ...state.interpretation, status: "explore" };
      }
      state.activeCard = false;
    });
  },
});

export const {
  showLevelInterventionCard,
  clearLevelInterventionCard,
  beginLevelCheck,
  clearLevelInterpretation,
  resetLevelAi,
} = levelAiSlice.actions;
export default levelAiSlice.reducer;
