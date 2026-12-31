PROGRAM main
  VAR
    SimHeartbeat : INT AT %MW0; (* counts while the simulation runs*)
    SimInputs : WORD AT %MW1; (* sensors bits*)
    ActX: INT AT %MW3; (*crane position in mm*)
    ActY: INT AT %MW4;
    ActZ: INT AT %MW5;
    DriveStatus : WORD AT %MW6; (*bits 0-2 drive faults, bit 3 back to home*)
    SimOutputs : WORD AT %MW20; (*motor bits*)
    TargetX : INT AT %MW21; (* crane target in mm*)
    TargetY : INT AT %MW22; 
    TargetZ : INT AT %MW23;
    PlcHeartbeat : INT AT %MW60; (*counts while this program runs*)
    BeatTimer : TON;
    SimTimer : TOF;
    SimBeatOld : INT;
    SimOk : BOOL; (*If simulate is connected*)
    EstopOk : BOOL;
    Homed : BOOL;
    HomeCrane : BOOL;
    HmiButtons : WORD AT %MW40; (* 0 = Start, 1 = Stop*)
    HmiHeartBeat : INT AT %MW42; (* count while CODESYS runs*)
    Mode : INT AT %MW61; (* 0 = stop, 2 = auto *)
    HmiTimer : TOF;
    HmiBeatOld : INT;
    HmiOk : BOOL; (*Connected to CODESYSS*)
    StartButton : BOOL;
    StopButton : BOOL;
    StartTrig : R_TRIG;
    Ready : BOOL;
    AutoOn : BOOL;
    Alarms : WORD AT %MW65; (* 0 = no alarm*)
    ResetButton : BOOL;
    InfeedJam : TON;
    OutfeedJam : TON;
    BinsLow : WORD AT %MW7; 
    BinsHigh : WORD AT %MW8;
    CraneStep : INT AT %MW62;
    Arrived : BOOL;
    TakeX : INT;
    TakeY : INT;
    PutX : INT;
    PutY : INT;
    Bin : INT;
    BinBit : DWORD;
    BinX : INT; 
    BinY : INT;
    ShipNext : BOOL;
    Blocked : BOOL;
    StepTimer : TON;
    StepOld : INT;
  END_VAR

(* 1. Heartbeat : Shows the simulation that this program is running *)
BeatTimer(IN := NOT BeatTimer.Q, PT := T#500ms);
IF BeatTimer.Q then
 PlcHeartbeat := (PlcHeartbeat + 1) MOD 1000;
END_IF;

(* 2. Simulation connection, heartbeat must keep chaning*)
SimTimer(IN := SimHeartbeat <> SimBeatOld, PT := T#2s);
SimBeatOld := SimHeartbeat;
SimOk := SimTimer.Q;

(* 3. Read the sensors*)
EstopOk := SimInputs.0;
Homed := DriveStatus.3;

(* 4 logic send the crane position*)
HomeCrane := SimOk AND EstopOk AND NOT Homed AND Alarms = 0;

(*5 Write the outputs*)
SimOutputs.2 := HomeCrane OR (AutoOn AND ActZ <= 2);
SimOutputs.3 := HomeCrane OR (AutoOn AND (ActZ <= 2 OR ActZ >= 598));
SimOutputs.4 := HomeCrane OR AutoOn;
SimOutputs.5 := HomeCrane;


(*6 Is CODESYS Connected ?*)
HmiTimer(IN := HmiHeartbeat <> HmiBeatold, PT := T#2s);
HmiBeatOld := HmiHeartbeat;
HmiOk := HmiTimer.Q;

(*7 Mod : 0(stop), 2(auto)*)
StartButton := HmiButtons.0;
StopButton := HmiButtons.1;
StartTrig(CLK := StartButton);
Ready := SimOk AND HmiOk AND EstopOk AND Homed;
IF Alarms <> 0 then
 Mode := 3;
ELSIF Mode = 3 OR StopButton OR NOT Ready then
 Mode := 0;
ELSIF StartTrig.Q then
 Mode := 2;
END_IF;
AutoOn := Mode = 2;

(*8 Conveyors run until a pallet reaches the end*)
SimOutputs.0 := AutoOn AND NOT SimInputs.2 AND (ActZ <= 2 OR ActX > 500);
SimOutputs.1 := AutoOn AND NOT SimInputs.4 AND (ActZ <= 2 OR ActX < 6500);

(*9. Alarms: each one stays on until Reset*)
ResetButton := HmiButtons.3;
SimOutputs.6 := ResetButton;
InfeedJam(IN := Simoutputs.0 AND SimInputs.1,PT := T#10s);
OutfeedJam(In := SimOutputs.1 AND Siminputs.3, PT := T#10s);
IF ResetButton then
 Alarms := 0;
END_IF;
Alarms.1 := NOT SimOk;
IF SimOk then
 Alarms.0 := Alarms.0 OR NOT EstopOk;
 Alarms.2 := Alarms.2 OR InfeedJam.Q;
 Alarms.3 := Alarms.3 OR OutfeedJam.Q;
 Alarms.5 := Alarms.5 OR DriveStatus.0 OR DriveStatus.1 OR DriveStatus.2;
END_IF;


(* 10. Crane: each step says where to go. When it has arrived, take the next step *)
IF NOT Homed OR ResetButton THEN
  CraneStep := 0;
END_IF;
CASE CraneStep OF
  0: TargetX := ActX; TargetY := ActY; TargetZ := 0; (* wait *)
  10: TargetX := TakeX; TargetY := TakeY; (* drive to the pallet *)
  20: TargetZ := 600; (* fork out *)
  30: TargetY := TakeY + 100; (* lift *)
  40: TargetZ := 0; (* fork in *)
  50: TargetX := PutX; TargetY := PutY + 100; (* drive to the bin *)
  60: TargetZ := 600; (* fork out *)
  70: TargetY := PutY; (* put down *)
  80: TargetZ := 0; (* fork in *)
END_CASE;
Arrived := ABS(ActX - TargetX) <= 3 AND ABS(ActY - TargetY) <= 3 AND ABS(ActZ - TargetZ) <= 2;
Blocked := CraneStep = 50 AND SimInputs.6;
IF AutoOn AND Arrived AND CraneStep > 0 AND NOT Blocked THEN
  CraneStep := (CraneStep + 10) MOD 90;
END_IF;

(* 11. New job: store one pallet, then ship one *)
IF AutoOn AND Arrived AND CraneStep = 0 THEN
  IF BinsLow = 16#FFFF AND BinsHigh = 16#00FF THEN
    ShipNext := TRUE; (* rack is full *)
  ELSIF BinsLow = 0 AND BinsHigh = 0 THEN
    ShipNext := FALSE; (* rack is empty *)
  END_IF;
  Bin := Bin MOD 24 + 1; (* look at the next bin *)
  BinBit := SHR(SHL(WORD_TO_DWORD(BinsHigh), 16) OR WORD_TO_DWORD(BinsLow), Bin - 1);
  BinX := ((Bin - 1) MOD 6 + 1) * 1000;
  BinY := (Bin - 1) / 6 * 800;
  IF NOT BinBit.0 AND (SimInputs.5 OR (SimInputs.2 AND NOT ShipNext)) THEN
    TakeX := 0; TakeY := 0; (* store: from the infeed to an empty bin *)
    PutX := BinX; PutY := BinY;
    CraneStep := SEL(SimInputs.5, 10, 50); (* 50 = pallet is already on the fork *)
    ShipNext := TRUE;
  ELSIF BinBit.0 AND ShipNext AND NOT SimInputs.5 THEN
    TakeX := BinX; TakeY := BinY; (* ship: from a full bin to the outfeed *)
    PutX := 7000; PutY := 0;
    CraneStep := 10;
    ShipNext := FALSE;
  END_IF;
END_IF;

(* 12. Crane alarms *)
StepTimer(IN := AutoOn AND CraneStep > 0 AND CraneStep = StepOld AND NOT Blocked, PT := T#20s);
StepOld := CraneStep;
Alarms.4 := Alarms.4 OR StepTimer.Q; (* a step takes too long *)
Alarms.6 := Alarms.6 OR (Blocked AND Arrived AND PutX < 7000); (* the bin is already full *)
Alarms.7 := Alarms.7 OR ((CraneStep = 50 OR CraneStep = 60) AND NOT SimInputs.5); (* pallet lost *)

END_PROGRAM