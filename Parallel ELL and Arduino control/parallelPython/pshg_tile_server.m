function pshg_tile_server(cmd)
% Command listener inside ScanImage's MATLAB, for pSHG_tile.py.
%
%   pshg_tile_server           start listening
%   pshg_tile_server('stop')   stop listening
%   pshg_tile_server('test')   check stage/ScanImage access without Python
%
% No toolboxes needed: Python writes each command to a small file in
%     <tempdir>\pshg_tile_link\cmd_<n>.txt
% and a MATLAB timer (every 0.1 s) runs it and writes the reply to
% reply_<n>.txt. MATLAB's tempdir and Python's tempfile.gettempdir() are the
% same folder for the same Windows user. Every command gets exactly one reply
% line ("ERR <message>" on failure):
%
%   PING                    -> PONG
%   POS                     -> POS x y z            (stage position, um)
%   MOVE x y [z]            -> DONE x y z           (waits until the stage arrives;
%                                                    z omitted or nan = z not moved)
%   SETTINGS                -> SETTINGS key=value|key=value...  (frame period, LOOP, saving)
%   SETSAVE stem|folder[|keep] -> OK                (creates folder, sets stem; counter = 1
%                                                    unless 'keep')
%   LOOP                    -> OK                   (presses LOOP, in the background)
%   STATE                   -> STATE idle|loop|...  (hSI.acqState; '... ERR msg' if
%                                                    the last LOOP failed to start)
%   ABORT                   -> OK                   (stops stage and acquisition)
%   API                     -> API ...              (which stage commands work here)
%
% The timer runs in MATLAB's event queue alongside ScanImage, so ScanImage
% keeps working normally while the listener is on.
if nargin == 0, cmd = 'start'; end
switch lower(cmd)
    case 'stop'
        t = timerfind('Name', 'pshg_tile_server');
        if ~isempty(t), stop(t); delete(t); end
        fprintf('pSHG tile server stopped.\n');
    case 'test'
        fprintf('%s\n', handle_line('API'));
        fprintf('%s\n', handle_line('POS'));
        fprintf('%s\n', handle_line('SETTINGS'));
        fprintf('%s\n', handle_line('STATE'));
    otherwise
        if ~isempty(timerfind('Name', 'pshg_tile_server'))
            fprintf('pSHG tile server already running.\n');
            return
        end
        d = link_dir();
        if ~exist(d, 'dir'), mkdir(d); end
        old = [dir(fullfile(d, 'cmd_*')); dir(fullfile(d, 'reply_*'))];
        for k = 1:numel(old), delete(fullfile(d, old(k).name)); end
        t = timer('Name', 'pshg_tile_server', 'ExecutionMode', 'fixedSpacing', ...
                  'Period', 0.1, 'BusyMode', 'drop', 'TimerFcn', @poll, ...
                  'ErrorFcn', @(~, e) warning('pshg_tile_server: %s', e.Data.message));
        start(t);
        fprintf('pSHG tile server listening (folder %s). Stop: pshg_tile_server(''stop'')\n', d);
end
end

% -------------------------------------------------------------------------
function d = link_dir()
d = fullfile(tempdir, 'pshg_tile_link');
end

function poll(~, ~)
d = link_dir();
files = dir(fullfile(d, 'cmd_*.txt'));
if isempty(files), return, end
[~, order] = sort({files.name});
for k = order
    name = files(k).name;
    id = name(5:end - 4);                         % cmd_<id>.txt
    f = fullfile(d, name);
    try
        line = strtrim(fileread(f));
    catch
        continue                                  % still being written: next poll
    end
    delete(f);
    reply = handle_line(line);
    tmp = fullfile(d, ['reply_' id '.tmp']);
    fid = fopen(tmp, 'w');
    fprintf(fid, '%s\n', reply);
    fclose(fid);
    movefile(tmp, fullfile(d, ['reply_' id '.txt']), 'f');
end
end

function reply = handle_line(line)
try
    hSI = evalin('base', 'hSI');
    parts = strsplit(strtrim(line));
    switch upper(parts{1})
        case 'PING'
            reply = 'PONG';
        case 'POS'
            reply = sprintf('POS %.3f %.3f %.3f', get_pos(hSI));
        case 'MOVE'
            target = nan(1, 3);
            target(1:numel(parts) - 1) = str2double(parts(2:min(end, 4)));
            if any(isnan(target(1:2))), error('MOVE needs x y [z] in um'); end
            if ~strcmpi(hSI.acqState, 'idle'), error('ScanImage is busy (%s)', hSI.acqState); end
            move_to(hSI, target);
            reply = sprintf('DONE %.3f %.3f %.3f', get_pos(hSI));
        case 'SETTINGS'
            % '|'-separated so folder names may contain spaces
            reply = sprintf(['SETTINGS frame_period=%g|acqs_per_loop=%g|frames_per_acq=%g|' ...
                             'logging=%g|state=%s|path=%s|stem=%s'], ...
                getnum(@() hSI.hRoiManager.scanFramePeriod), getnum(@() hSI.acqsPerLoop), ...
                getnum(@() hSI.hStackManager.framesPerSlice), ...
                getnum(@() hSI.hChannels.loggingEnable), char(hSI.acqState), ...
                char(hSI.hScan2D.logFilePath), char(hSI.hScan2D.logFileStem));
        case 'SETSAVE'
            % SETSAVE stem|folder        -> file counter reset to 1 (new tile folder)
            % SETSAVE stem|folder|keep   -> counter left alone (restoring the user's folder)
            f = strtrim(strsplit(strtrim(line(numel('SETSAVE') + 1:end)), '|'));
            if numel(f) < 2, error('SETSAVE needs stem|folder'); end
            if ~exist(f{2}, 'dir'), mkdir(f{2}); end
            hSI.hScan2D.logFilePath = f{2};
            hSI.hScan2D.logFileStem = f{1};
            if numel(f) < 3 || ~strcmpi(f{3}, 'keep')
                hSI.hScan2D.logFileCounter = 1;
            end
            reply = 'OK';
        case 'LOOP'
            % startLoop() blocks while ScanImage arms (~12 s here), so start it from
            % a one-shot timer and reply at once. Python then asks STATE: that reply
            % can only be written once startLoop has returned, i.e. once ScanImage
            % is armed. A startLoop error is reported with the next STATE.
            if ~strcmpi(hSI.acqState, 'idle'), error('ScanImage is busy (%s)', hSI.acqState); end
            setappdata(0, 'pshg_loop_err', '');
            t1 = timer('Name', 'pshg_start_loop', 'StartDelay', 0.05, ...
                       'TimerFcn', @start_loop, 'StopFcn', @(t, ~) delete(t));
            start(t1);
            reply = 'OK';
        case 'STATE'
            reply = ['STATE ' char(hSI.acqState)];
            e = getappdata(0, 'pshg_loop_err');
            if ~isempty(e)
                reply = [reply ' ERR ' e];
                setappdata(0, 'pshg_loop_err', '');
            end
        case 'ABORT'
            try, hSI.hMotors.stop(); catch, end     % stop any stage move
            hSI.abort();                            % hidden method in SI 2023
            reply = 'OK';
        case 'API'
            reply = ['API ' api_report(hSI)];
        otherwise
            error('unknown command "%s"', parts{1});
    end
catch err
    reply = ['ERR ' strrep(err.message, newline, ' ')];
end
end

% -------------------------------------------------------------------------
% Stage access. ScanImage's motor interface has changed between versions, so
% try the 2020+ names first and fall back to the older ones.
function p = get_pos(hSI)
% ask the controller first, so this is where the stage IS, not a stored value
try, hSI.hMotors.queryPosition(); catch, end
try
    p = hSI.hMotors.samplePosition;
catch
    p = hSI.hMotors.motorPosition;
end
p = double(p(1:3));
end

function move_to(hSI, target)
% target in ScanImage's sample-relative coordinates (the same frame as
% samplePosition). NaN axes are not moved (moveSample fills them in with the
% current position), so pSHG_tile.py never commands z.
%
% The move is started asynchronously and arrival is detected here, from the
% controller's own position: a blocking moveSample waited ~10 s per move on
% this ProScan regardless of distance. Arrival = within tol_um on two
% consecutive reads.
tol_um = 1.0;
timeout_s = 60;
ax = ~isnan(target);
p = get_pos(hSI);
if max(abs(p(ax) - target(ax))) <= tol_um
    return            % already there
end
try
    hSI.hMotors.moveSample(target, true);          % async: returns at once
catch e0
    try
        hSI.hMotors.moveSample(target);            % fall back to blocking
    catch e1
        try
            hSI.hMotors.motorPosition = target;
        catch e2
            error('cannot move stage (moveSample async: %s | blocking: %s | motorPosition: %s)', ...
                  e0.message, e1.message, e2.message);
        end
    end
end
t0 = tic;
hits = 0;
while hits < 2
    if toc(t0) > timeout_s
        error('stage did not reach target within %d s (at %s)', timeout_s, mat2str(p, 6));
    end
    pause(0.05);
    try
        p = get_pos(hSI);
    catch
        continue      % controller busy mid-move: try again
    end
    if max(abs(p(ax) - target(ax))) <= tol_um
        hits = hits + 1;
    else
        hits = 0;
    end
end
end

function start_loop(~, ~)
try
    hSI = evalin('base', 'hSI');
    hSI.startLoop();
catch err
    setappdata(0, 'pshg_loop_err', strrep(err.message, newline, ' '));
end
end

function s = api_report(hSI)
s = '';
try, hSI.hMotors.samplePosition; s = [s 'samplePosition=yes ']; catch, s = [s 'samplePosition=no ']; end
try, hSI.hMotors.motorPosition;  s = [s 'motorPosition=yes '];  catch, s = [s 'motorPosition=no '];  end
s = [s 'moveSample=' yesno(ismethod(hSI.hMotors, 'moveSample')) ' '];
s = [s 'startLoop=' yesno(ismethod(hSI, 'startLoop')) ' '];
mc = metaclass(hSI);                       % includes hidden methods (abort is hidden)
s = [s 'abort=' yesno(any(strcmp({mc.MethodList.Name}, 'abort')))];
end

function t = yesno(b)
if b, t = 'yes'; else, t = 'no'; end
end

function v = getnum(f)
try
    v = double(f());
    if isempty(v), v = NaN; end
    v = v(1);
catch
    v = NaN;
end
end
