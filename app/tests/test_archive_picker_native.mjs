import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync,writeFileSync,mkdirSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
const project=fileURLToPath(new URL('..',import.meta.url));
const work=path.resolve(project,'../work/archive-destination-mac-20261109');
test('isolated production WK bridge and real NSOpenPanel', {skip:process.env.ARCHIVE_NATIVE_TEST!=='1'},()=>{
 mkdirSync(work+'/native-build/ArchivePickerNativeTest.app/Contents/MacOS',{recursive:true});
 writeFileSync(work+'/native-build/ArchivePickerNativeTest.app/Contents/Info.plist',`<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleExecutable</key><string>ArchivePickerNativeTest</string><key>CFBundleIdentifier</key><string>test.shiguang.archivepicker.isolated</string><key>CFBundleName</key><string>ArchivePickerNativeTest</string><key>CFBundlePackageType</key><string>APPL</string></dict></plist>`);
 let source=readFileSync(project+'/desktop-shell-src/main.swift','utf8');
 source=source.slice(0,source.lastIndexOf('let app = NSApplication.shared'));
 source=source.replace('var DATA_DIR = initialDataDirectory()', 'var DATA_DIR = ProcessInfo.processInfo.environment["SHIGUANG_DATA_DIR"]!');
 source+='\n'+readFileSync(project+'/tests/ArchivePickerNativeTests.swift','utf8')+'\nrunArchivePickerNativeTests()\n';
 writeFileSync(work+'/native-build/main.swift',source);
 const build=spawnSync('swiftc',[work+'/native-build/main.swift','-o',work+'/native-build/ArchivePickerNativeTest.app/Contents/MacOS/ArchivePickerNativeTest'],{encoding:'utf8',timeout:120000});
 writeFileSync(work+'/native-build/build.log',build.stdout+build.stderr);assert.equal(build.status,0,build.stderr);
 if(process.env.ARCHIVE_NATIVE_BUILD_ONLY==='1')return;
 const run=spawnSync(work+'/native-build/ArchivePickerNativeTest.app/Contents/MacOS/ArchivePickerNativeTest',[],{encoding:'utf8',timeout:165000,env:{...process.env,
  SHIGUANG_DATA_DIR:work+'/native-data',SHIGUANG_PORT:'51731',ARCHIVE_PICKER_FIXTURE:work}});
 writeFileSync(work+'/native-build/run.log',run.stdout+run.stderr);assert.equal(run.status,0,run.stdout+run.stderr);
});
