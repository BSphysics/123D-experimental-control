function pshg_saveinfo(src, evt, varargin)
% ScanImage user function for the pSHG acquisition script.
%
% On acquisition start (GRAB/LOOP pressed), writes ScanImage's save folder,
% file stem and LOOP settings to
%     <tempdir>\scanimage_save_path.txt
% pSHG_acquisition_MIRA_v03.py uses it to
%   - check the LOOP settings match the polarisation sequence before triggering
%   - space its "are you ready?" triggers by more than one frame
%   - move its .log/.csv next to the TIFF at the end
%
% Install: put this file on the MATLAB path, then in ScanImage open
%   Settings > User Functions, add a row:  Event = acqModeStart,
%   UserFcnName = pshg_saveinfo, Enable = ticked.
% (Save it in the user settings / .usr file so it survives restarts.)
%
% Every value is read in its own try/catch: a property that doesn't exist in
% this ScanImage version is written as NaN (Python then treats it as unknown),
% and nothing here can interrupt an acquisition.
try
    hSI = src.hSI;
    f = fullfile(tempdir, 'scanimage_save_path.txt');
    fid = fopen(f, 'w');
    if fid < 0
        warning('pshg_saveinfo: cannot write %s', f);
        return
    end
    fprintf(fid, 'path=%s\n',        getstr(@() hSI.hScan2D.logFilePath));
    fprintf(fid, 'stem=%s\n',        getstr(@() hSI.hScan2D.logFileStem));
    fprintf(fid, 'counter=%g\n',     getnum(@() hSI.hScan2D.logFileCounter));
    fprintf(fid, 'logging=%g\n',     getnum(@() hSI.hChannels.loggingEnable));
    fprintf(fid, 'frame_period=%g\n', getnum(@() hSI.hRoiManager.scanFramePeriod));
    fprintf(fid, 'acqs_per_loop=%g\n', getnum(@() hSI.acqsPerLoop));
    fprintf(fid, 'frames_per_acq=%g\n', getnum(@() hSI.hStackManager.framesPerSlice));
    fprintf(fid, 'time=%s\n', datestr(now, 'yyyy-mm-ddTHH:MM:SS'));
    fclose(fid);
catch err
    warning('pshg_saveinfo: %s', err.message);
end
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

function s = getstr(f)
try
    s = char(f());
catch
    s = '';
end
end
